"""Console output presenter port."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ConsolePresenter(Protocol):
    """Port for presenting human-readable or machine-readable CLI output."""

    def step(self, message: str) -> None:
        """Emit a progress step message."""
        ...

    def info(self, message: str) -> None:
        """Emit an informational message."""
        ...

    def warn(self, message: str) -> None:
        """Emit a warning message."""
        ...

    def error(self, message: str) -> None:
        """Emit an error message."""
        ...

    def render_result(
        self,
        command: str,
        ok: bool,
        exit_code: int,
        data: Mapping[str, Any] | None = None,
        *,
        warnings: Sequence[str] = (),
        error: Mapping[str, Any] | str | None = None,
    ) -> None:
        """Render the final structured outcome of a command."""
        ...


__all__ = ["ConsolePresenter"]
