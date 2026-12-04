"""Logging and ANSI-stripping tee utilities for devflow."""

from __future__ import annotations

import contextlib
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TextIO

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from ``text``."""
    return _ANSI_ESCAPE_RE.sub("", text)


class _AnsiStrippingTeeStream:
    """Write-through stream forwarding raw text to primary and ANSI-free text to log."""

    def __init__(self, primary: TextIO, log_file: TextIO) -> None:
        self._primary = primary
        self._log_file = log_file

    def write(self, data: str) -> int:
        written = self._primary.write(data)
        self._log_file.write(strip_ansi(data))
        return written

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        self._primary.flush()
        self._log_file.flush()

    def isatty(self) -> bool:
        isatty_fn = getattr(self._primary, "isatty", None)
        return bool(isatty_fn()) if callable(isatty_fn) else False

    @property
    def encoding(self) -> str:
        return getattr(self._primary, "encoding", "utf-8")

    def fileno(self) -> int:
        return self._primary.fileno()


@contextlib.contextmanager
def tee_output_to_file(path: Path | str, *, append: bool = False) -> Iterator[Path]:
    """Tee ``sys.stdout`` and ``sys.stderr`` to ``path`` with ANSI sequences stripped."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"

    with target.open(mode, encoding="utf-8") as log_handle:
        stdout_tee = _AnsiStrippingTeeStream(sys.stdout, log_handle)
        stderr_tee = _AnsiStrippingTeeStream(sys.stderr, log_handle)
        with (
            contextlib.redirect_stdout(stdout_tee),  # type: ignore[arg-type]
            contextlib.redirect_stderr(stderr_tee),  # type: ignore[arg-type]
        ):
            try:
                yield target
            finally:
                stdout_tee.flush()
                stderr_tee.flush()


__all__ = ["strip_ansi", "tee_output_to_file"]
