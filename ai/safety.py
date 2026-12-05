from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePath

from ai.security.ast_policy import (
    action_has_external_or_mutating_effect,
    format_taint_escalation_reason,
)
from ai.security.taint import TaintTracker
from core.parser import CommandParser


@dataclass(frozen=True)
class SafetyDecision:
    requires_approval: bool
    reason: str = ""
    level: str = "low"


class SafetyPolicy:
    """Classify impact without interrupting safe, everyday assistant actions."""

    DESTRUCTIVE_COMMANDS = {
        "delete",
        "remove",
        "del",
        "kill",
        "taskkill",
    }

    FILE_RELOCATION_COMMANDS = {
        "shift",
        "move",
        "rename",
        "ren",
    }

    EXTERNAL_OR_BULK_COMMANDS = {
        "download",
        "curl",
        "wget",
        "unzip",
        "extract",
        "gcommit",
        "gc",
        "gpull",
        "gpl",
        "gpush",
        "gps",
        "gcheckout",
        "gco",
    }

    NATIVE_WRAPPERS = {"run", "exec", "native"}

    # These programs cannot turn into general-purpose code execution through
    # their normal arguments, so inspection requests should remain frictionless.
    SAFE_NATIVE_PROGRAMS = {"hostname", "systeminfo", "tasklist", "whoami"}
    VERSION_ARGS_BY_PROGRAM = {
        "dotnet": {"--version"},
        "java": {"-version", "--version"},
        "node": {"-v", "--version"},
        "npm": {"-v", "--version"},
        "pip": {"-v", "--version"},
        "pip3": {"-v", "--version"},
        "py": {"-V", "--version"},
        "python": {"-V", "--version"},
        "python3": {"-V", "--version"},
    }
    SAFE_PIP_SUBCOMMANDS = {"check", "freeze", "list", "show"}
    SAFE_NPM_SUBCOMMANDS = {"audit", "list", "outdated", "view"}
    EXECUTABLE_FILE_SUFFIXES = {
        ".bat", ".cmd", ".com", ".exe", ".lnk", ".msi", ".msix", ".ps1", ".scr",
    }

    def __init__(self) -> None:
        self.parser = CommandParser()

    def check_action(
        self,
        action: str,
        command: str = "",
        *,
        taint: TaintTracker | None = None,
        from_untrusted: bool = False,
    ) -> SafetyDecision:
        action = action.lower().strip()
        if action == "code_write":
            reason = "AI-generated file changes need review before they are applied."
            if (taint and taint.is_tainted) or from_untrusted:
                reason = format_taint_escalation_reason(
                    reason, from_untrusted=from_untrusted, taint=taint
                )
            return self._approval(reason, level="critical" if (taint and taint.is_tainted) else "high")
        if action == "screenshot":
            if (taint and taint.is_tainted) or from_untrusted:
                return self._approval(
                    format_taint_escalation_reason(
                        "Screenshot requested during a tainted session.",
                        from_untrusted=from_untrusted,
                        taint=taint,
                    ),
                    level="critical",
                )
            return SafetyDecision(False, "Explicit screenshot request.", "low")
        if action in {"tool", "browser"}:
            from ai.risk_classifier import classify_risk

            decision = classify_risk(
                action, command, source="local", from_untrusted=from_untrusted, taint=taint
            )
            level = "low" if decision.tier == 0 else "medium" if decision.tier == 1 else "critical"
            return SafetyDecision(decision.requires_approval, decision.reason, level)
        if action != "shell":
            return SafetyDecision(False, "Conversational response.", "low")

        base = self.check_shell_command(command)
        if not base.requires_approval and ((taint and taint.is_tainted) or from_untrusted):
            if from_untrusted or action_has_external_or_mutating_effect(
                "shell", command, 0, base.level
            ):
                return self._approval(
                    format_taint_escalation_reason(
                        base.reason, from_untrusted=from_untrusted, taint=taint
                    ),
                    level="critical",
                )
        return base

    def check_shell_command(self, command: str) -> SafetyDecision:
        raw = command.strip()
        if not raw:
            return SafetyDecision(False, "No executable action.", "low")
        if raw.split(maxsplit=1)[0].lower() in self.NATIVE_WRAPPERS:
            return self.check_powershell_command(raw)

        try:
            parsed_parts = self.parser.parse_line(raw)
        except Exception:
            parsed_parts = []
        if not parsed_parts:
            # RiftShell uses the same parser and therefore will not execute an
            # invalid/empty line. A confirmation here would not add protection.
            return SafetyDecision(False, "No valid executable action.", "low")

        medium_reason = ""
        for part in parsed_parts:
            for parsed in part.pipeline.commands:
                name = parsed.name.lower()
                if name in self.DESTRUCTIVE_COMMANDS:
                    return self._approval(
                        f"`{name}` can permanently remove data or stop a process.",
                        level="critical",
                    )

                if name in self.FILE_RELOCATION_COMMANDS:
                    return self._approval(
                        f"`{name}` changes an existing file or folder location.",
                        level="high",
                    )

                if name in self.EXTERNAL_OR_BULK_COMMANDS:
                    return self._approval(
                        f"`{name}` can change many files, contact an external service, or alter Git history.",
                        level="high",
                    )

                if name in self.NATIVE_WRAPPERS:
                    native_decision = self._check_native_command(parsed.args)
                    if native_decision.requires_approval:
                        return native_decision

                if name in {"gbranch", "gb"} and not self._safe_branch_args(parsed.args):
                    return self._approval(
                        "This Git branch command can create, rename, or delete a branch.",
                        level="high",
                    )

                if name in {"open", "start"} and parsed.args:
                    suffix = PurePath(parsed.args[0].strip("\"'")).suffix.lower()
                    if suffix in self.EXECUTABLE_FILE_SUFFIXES:
                        return self._approval(
                            f"Opening a `{suffix}` file can execute code on this computer.",
                            level="high",
                        )

                if parsed.redirect_path:
                    medium_reason = "The command writes terminal output to a local file."

                if name in {
                    "alias", "duplicate", "copy", "makefile", "touch", "makefolder",
                    "mkdir", "open", "start", "save", "setvar", "let", "theme",
                    "zip", "compress", "note", "browser",
                }:
                    medium_reason = f"`{name}` makes a local, limited, and recoverable change."

        if medium_reason:
            return SafetyDecision(False, medium_reason, "medium")
        return SafetyDecision(False, "Read-only or session-local action.", "low")

    MANUAL_CATASTROPHIC_PATTERNS = (
        (re.compile(r"\b(?:rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|del\s+/s|rd\s+/s|rmdir\s+/s|deltree)\b", re.I),
         "Recursive deletion can permanently remove folders and files."),
        (re.compile(r"\bremove-item\b[^\r\n;|&]*-recurse\b", re.I),
         "`Remove-Item -Recurse` can permanently delete an entire directory tree."),
        (re.compile(r"\b(?:format-volume|clear-disk|initialize-disk|format\s+[a-z]:)\b", re.I),
         "Disk formatting or clearing will erase drive data."),
        (re.compile(r"\b(?:reg(?:\.exe)?\s+delete|sc(?:\.exe)?\s+delete)\b", re.I),
         "Deleting Windows Registry keys or system services can destabilize the OS."),
        (re.compile(r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f)\b", re.I),
         "This Git command permanently discards uncommitted workspace changes."),
        (re.compile(r"\b(?:iwr|irm|curl|wget)\b[^\r\n]*\|\s*(?:iex|invoke-expression|powershell|pwsh|cmd|sh|bash)\b", re.I),
         "Piping a remote download directly into a shell executes unverified code."),
        (re.compile(r"\b(?:stop-computer|restart-computer|shutdown(?:\.exe)?\s+/[sr])\b", re.I),
         "This command shuts down or restarts the computer."),
    )

    def check_manual_powershell_command(self, command: str) -> SafetyDecision:
        """Guard interactive human PowerShell input ONLY against catastrophic footguns.

        Everyday developer workflows (`ls`, `git`, `pytest`, `npm`, pipelines, variables)
        run natively without interruption; Orbit AI proposals still use strict fail-closed
        `check_powershell_command`.
        """
        raw = command.strip()
        if not raw:
            return SafetyDecision(False, "No executable action.", "low")
        for pattern, reason in self.MANUAL_CATASTROPHIC_PATTERNS:
            if pattern.search(raw):
                return self._approval(reason, level="critical")
        return SafetyDecision(False, "Interactive developer command.", "low")

    def check_powershell_command(self, command: str) -> SafetyDecision:
        """The legacy parser is not a PowerShell parser. Fail closed on syntax
        that can hide another expression, script block or command expansion.
        This classification never rewrites what will be executed.
        """
        raw = command.strip()
        if not raw:
            return SafetyDecision(False, "No executable action.", "low")
        if re.search(r"[\r\n`$;|&><(){}@]", raw):
            return self._approval("This PowerShell expression can execute code or change files; review the complete command.", level="high")
        parsed = self.parser.parse(raw)
        if parsed is None:
            return self._approval("The native command could not be classified.", level="high")
        args = [parsed.name, *parsed.args]
        if args[0].lower() in self.NATIVE_WRAPPERS:
            args = args[1:]
        if args and args[0].lower() in {"cd", "chdir", "set-location", "pwd", "get-location", "clear", "cls", "clear-host"}:
            return SafetyDecision(False, "Session-local navigation or display change.", "low")
        return self._check_native_command(args)

    def _check_native_command(self, args: list[str]) -> SafetyDecision:
        if not args:
            return self._approval("An empty native command cannot be validated.", level="high")

        program = PurePath(args[0].strip("\"'")).name.lower()
        if program.endswith(".exe"):
            program = program[:-4]
        native_args = [arg.strip("\"'") for arg in args[1:]]
        lowered_args = [arg.lower() for arg in native_args]

        if program in self.SAFE_NATIVE_PROGRAMS:
            return SafetyDecision(False, f"`{program}` only inspects system state.", "low")

        if program == "ipconfig" and all(
            arg in {"/all", "/displaydns", "/showclassid"} for arg in lowered_args
        ):
            return SafetyDecision(False, "`ipconfig` only inspects network state.", "low")

        if program in self.VERSION_ARGS_BY_PROGRAM and native_args and all(
            arg in self.VERSION_ARGS_BY_PROGRAM[program] for arg in native_args
        ):
            return SafetyDecision(False, f"`{program}` only reports version information.", "low")

        if program == "git" and self._is_safe_git_inspection(lowered_args):
            return SafetyDecision(False, f"`git {lowered_args[0]}` is a read-only Git inspection.", "low")

        if program in {"pip", "pip3"} and lowered_args and lowered_args[0] in self.SAFE_PIP_SUBCOMMANDS:
            return SafetyDecision(False, f"`{program} {lowered_args[0]}` inspects the Python environment.", "low")

        if (
            program == "npm"
            and lowered_args
            and lowered_args[0] in self.SAFE_NPM_SUBCOMMANDS
            and "--fix" not in lowered_args
            and "--force" not in lowered_args
        ):
            return SafetyDecision(False, f"`npm {lowered_args[0]}` inspects package information.", "low")

        return self._approval(
            f"Native command `{program}` can execute code outside RiftShell's controlled command set.",
            level="high",
        )

    @staticmethod
    def _is_safe_git_inspection(args: list[str]) -> bool:
        if not args:
            return False
        subcommand, rest = args[0], args[1:]
        if subcommand in {"diff", "log", "show", "status"}:
            return True
        if subcommand == "branch":
            return SafetyPolicy._safe_branch_args(rest)
        if subcommand == "remote":
            return not rest or rest[0] in {"-v", "get-url", "show"}
        return False

    @staticmethod
    def _safe_branch_args(args: list[str]) -> bool:
        safe_branch_args = {"-a", "--all", "--list", "--show-current", "-v", "-vv"}
        return all(arg.lower() in safe_branch_args for arg in args)

    @staticmethod
    def _approval(reason: str, *, level: str) -> SafetyDecision:
        return SafetyDecision(True, reason, level)

