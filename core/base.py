from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class CommandResult:
    output: str = ""
    success: bool = True
    exit_shell: bool = False
    actions: dict[str, object] = field(default_factory=dict)
    exit_code: int | None = None
    duration_ms: float | None = None


class BaseCommand(ABC):
    name: str = ""
    aliases: list[str] = []
    description: str = ""
    usage: str = ""

    @abstractmethod
    def execute(self, ctx, args: list[str]) -> CommandResult:
        raise NotImplementedError
