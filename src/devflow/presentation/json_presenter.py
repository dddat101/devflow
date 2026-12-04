"""Machine-readable single-object JSON presenter."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any, TextIO

from devflow.infra.logging_utils import strip_ansi

_SCHEMA_VERSION = 1


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return strip_ansi(value)
    if isinstance(value, Path):
        return strip_ansi(str(value))
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return strip_ansi(str(value))


class JsonPresenter:
    """``ConsolePresenter`` emitting a single schema-versioned JSON object to stdout."""

    def __init__(
        self,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        *,
        verbose: bool = False,
    ) -> None:
        self._stdout: TextIO = stdout if stdout is not None else sys.stdout
        self._stderr: TextIO = stderr if stderr is not None else sys.stderr
        self.verbose = bool(verbose)
        self._warnings: list[str] = []

    def step(self, message: str) -> None:
        """Emit step diagnostics strictly to stderr when ``verbose=True``."""
        if self.verbose:
            self._stderr.write(f"[step] {strip_ansi(message)}\n")
            self._stderr.flush()

    def info(self, message: str) -> None:
        """Emit info diagnostics strictly to stderr when ``verbose=True``."""
        if self.verbose:
            self._stderr.write(f"[info] {strip_ansi(message)}\n")
            self._stderr.flush()

    def warn(self, message: str) -> None:
        """Record warning for JSON payload and emit to stderr when ``verbose=True``."""
        clean = strip_ansi(message)
        self._warnings.append(clean)
        if self.verbose:
            self._stderr.write(f"[warn] {clean}\n")
            self._stderr.flush()

    def error(self, message: str) -> None:
        """Emit error diagnostics strictly to stderr when ``verbose=True``."""
        if self.verbose:
            self._stderr.write(f"[error] {strip_ansi(message)}\n")
            self._stderr.flush()

    def live_status(self, message: str) -> AbstractContextManager[None]:
        """Never pollute stdout; emit step to stderr only when ``verbose=True``."""
        if self.verbose:
            self.step(message)
        return nullcontext()

    def stream_line(self, line: str, *, is_stderr: bool = False) -> None:
        """Suppress live subprocess streaming on stdout to preserve JSON purity."""
        if self.verbose:
            self._stderr.write(strip_ansi(line))
            self._stderr.flush()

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
        """Write a single valid JSON object on stdout with zero ANSI sequences."""
        combined_warnings: list[str] = []
        seen: set[str] = set()
        for item in [*self._warnings, *(strip_ansi(str(w)) for w in warnings)]:
            if item not in seen:
                seen.add(item)
                combined_warnings.append(item)

        if error is None:
            error_payload: dict[str, Any] | None = None
        elif isinstance(error, Mapping):
            error_payload = _sanitize_json_value(error)
        else:
            error_payload = {"message": strip_ansi(str(error))}

        payload: dict[str, Any] = {
            "schema_version": _SCHEMA_VERSION,
            "command": strip_ansi(command),
            "ok": bool(ok),
            "exit_code": int(exit_code),
            "data": _sanitize_json_value(data) if data is not None else {},
            "warnings": combined_warnings,
            "error": error_payload,
        }
        self._stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        self._stdout.flush()


__all__ = ["JsonPresenter"]
