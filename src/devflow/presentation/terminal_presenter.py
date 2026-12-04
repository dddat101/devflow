"""Human-readable flat terminal presenter with conditional ANSI badges."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from typing import Any, TextIO

_BADGE_ANSI_CODES: dict[str, str] = {
    "PASS": "\x1b[1;32m",
    "FAIL": "\x1b[1;31m",
    "WARN": "\x1b[1;33m",
    "STALE": "\x1b[35m",
    "INFO": "\x1b[36m",
}
_ANSI_RESET = "\x1b[0m"


class TerminalPresenter:
    """Flat, copy-paste-friendly ``ConsolePresenter`` for terminal output."""

    def __init__(
        self,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        *,
        color: bool = True,
        verbose: bool = False,
    ) -> None:
        self._stdout: TextIO = stdout if stdout is not None else sys.stdout
        self._stderr: TextIO = stderr if stderr is not None else sys.stderr
        self.color = bool(color)
        self.verbose = bool(verbose)

    def badge(self, label: str) -> str:
        """Render a status badge such as ``PASS``, ``FAIL``, ``WARN``, ``STALE``, or ``INFO``."""
        upper = label.upper()
        plain = f"[{upper}]"
        if not self.color:
            return plain
        code = _BADGE_ANSI_CODES.get(upper)
        if not code:
            return plain
        return f"{code}{plain}{_ANSI_RESET}"

    def step(self, message: str) -> None:
        """Emit a progress step message to stdout."""
        self._stdout.write(f"{self.badge('INFO')} {message}\n")
        self._stdout.flush()

    def info(self, message: str) -> None:
        """Emit an informational message to stdout."""
        self._stdout.write(f"{self.badge('INFO')} {message}\n")
        self._stdout.flush()

    def warn(self, message: str) -> None:
        """Emit a warning message to stderr."""
        self._stderr.write(f"{self.badge('WARN')} {message}\n")
        self._stderr.flush()

    def error(self, message: str) -> None:
        """Emit an error message to stderr."""
        self._stderr.write(f"{self.badge('FAIL')} {message}\n")
        self._stderr.flush()

    def live_status(self, message: str) -> AbstractContextManager[None]:
        """Emit a status message immediately before a blocking operation."""
        self.step(message)
        return nullcontext()

    def stream_line(self, line: str, *, is_stderr: bool = False) -> None:
        """Forward live subprocess output directly to stderr/stdout."""
        stream = self._stderr if is_stderr else self._stdout
        stream.write(line)
        stream.flush()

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
        """Render the final command outcome as flat, copy-paste-friendly lines."""
        status_badge = self.badge("PASS" if ok else "FAIL")
        self._stdout.write(f"{status_badge} {command} (exit_code={exit_code})\n")

        if data:
            self._write_mapping(data, prefix="")

        for warning in warnings:
            self._stdout.write(f"{self.badge('WARN')} {warning}\n")

        if error is not None:
            if isinstance(error, Mapping):
                detail = ", ".join(f"{k}={v}" for k, v in error.items() if v is not None)
                self._stdout.write(f"{self.badge('FAIL')} {detail or 'Command failed'}\n")
            else:
                self._stdout.write(f"{self.badge('FAIL')} {error}\n")

        self._stdout.flush()

    def _write_mapping(self, mapping: Mapping[str, Any], *, prefix: str) -> None:
        for key, value in mapping.items():
            label = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, Mapping):
                self._write_mapping(value, prefix=label)
            elif isinstance(value, (list, tuple)):
                rendered_items = ", ".join(self._format_scalar(item) for item in value)
                self._stdout.write(f"{label}: [{rendered_items}]\n")
            else:
                self._stdout.write(f"{label}: {self._format_scalar(value)}\n")

    def _format_scalar(self, value: Any) -> str:
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == "stale":
                return self.badge("STALE")
            if normalized == "passed":
                return f"{self.badge('PASS')} passed" if self.verbose else "passed"
            if normalized == "failed":
                return f"{self.badge('FAIL')} failed" if self.verbose else "failed"
            return value
        return str(value)


__all__ = ["TerminalPresenter"]
