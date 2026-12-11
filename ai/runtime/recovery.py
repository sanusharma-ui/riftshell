"""Task-wide repair accounting, independent of prompt compaction and approvals."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RecoveryState:
    max_retries: int = 3
    failures: int = 0
    unresolved: dict[str, str] = field(default_factory=dict)

    def fail(self, key: str, detail: str) -> str:
        self.failures += 1
        self.unresolved[key] = detail[-4000:]
        return (
            f"Repair budget: {max(0, self.max_retries - self.failures + 1)} attempt(s) remaining. "
            "Inspect the error and relevant source, identify the cause, make a targeted correction, "
            "then rerun the failed check. Do not repeat an unchanged failing action or claim success."
        )

    def succeed(self, key: str) -> None:
        self.unresolved.pop(key, None)
        # Corrected discovery arguments may legitimately select a different file.
        tool = key.split("::", 1)[0]
        if tool in {"read_file", "read_symbol", "find_symbol", "list_dir", "glob_files", "search_code", "edit_file", "write_file", "update_plan"}:
            for failed_key in list(self.unresolved):
                if failed_key.split("::", 1)[0] == tool:
                    self.unresolved.pop(failed_key)

    @property
    def exhausted(self) -> bool:
        # The initial failure is not itself a retry.
        return self.failures > self.max_retries


def is_verification_command(command: str) -> bool:
    """Recognize checks whose successful exit is meaningful verification evidence."""
    return bool(verification_kind(command))


def verification_kind(command: str) -> str:
    from ai.engine.diagnostics import _split_command_tokens

    tokens = _split_command_tokens(command) or []
    tokens = [token.lower() for token in tokens]
    if not tokens or any(token in {"--version", "--help", "-h", "--collect-only", "--collectonly"} for token in tokens):
        return ""
    if tokens[0] in {"python", "python3", "py"} and len(tokens) >= 3 and tokens[1] == "-m":
        tokens = tokens[2:]
    if tokens[0] in {"pytest", "unittest"}:
        return "tests"
    if (
        tokens[0] == "compileall"
        or tokens[:2] == ["ruff", "check"]
        or (tokens[0] == "node" and "--check" in tokens)
        or (tokens[0] == "tsc" and "--noemit" in tokens)
    ):
        return "lint"
    return ""
