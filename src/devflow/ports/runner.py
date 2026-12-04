"""Command execution port and result value object."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class CommandResult:
    """Immutable outcome of executing an external command."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0


@runtime_checkable
class CommandRunner(Protocol):
    """Port for running subprocesses or shell commands."""

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        """Execute ``argv`` and return a ``CommandResult``."""
        ...

    def format_command(self, argv: Sequence[str]) -> str:
        """Format ``argv`` into a shell-safe display string."""
        ...


__all__ = ["CommandResult", "CommandRunner"]
