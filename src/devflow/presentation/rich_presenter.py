"""Rich-powered terminal presenter with live spinners, streaming logs, and crisp tables."""

from __future__ import annotations

import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Any, TextIO

from rich.console import Console
from rich.table import Table
from rich.text import Text

_BADGE_STYLES: dict[str, str] = {
    "PASS": "bold green",
    "FAIL": "bold red",
    "WARN": "bold yellow",
    "STALE": "bold magenta",
    "INFO": "bold cyan",
}


class RichPresenter:
    """``ConsolePresenter`` backed by ``rich.console.Console``.

    Routes structured final summaries to ``stdout`` and live progress logs,
    animated spinners, and streaming subprocess output to ``stderr``.
    """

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
        self._out_console = Console(
            file=self._stdout,
            color_system="standard" if self.color else None,
            no_color=not self.color,
            force_terminal=self.color,
            soft_wrap=True,
            highlight=False,
        )
        self._err_console = Console(
            file=self._stderr,
            color_system="standard" if self.color else None,
            no_color=not self.color,
            force_terminal=self.color,
            soft_wrap=True,
            highlight=False,
        )

    def _timestamp(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def _emit_log(self, level: str, message: str) -> None:
        upper = level.upper()
        style = _BADGE_STYLES.get(upper, "bold")
        line = Text()
        line.append(f"{self._timestamp()} ", style="dim")
        line.append(f"[{upper}]", style=style)
        line.append(f" {message}")
        self._err_console.print(line)

    def step(self, message: str) -> None:
        """Emit a timestamped progress step to stderr."""
        self._emit_log("INFO", message)

    def info(self, message: str) -> None:
        """Emit a timestamped informational message to stderr."""
        self._emit_log("INFO", message)

    def warn(self, message: str) -> None:
        """Emit a timestamped warning message to stderr."""
        self._emit_log("WARN", message)

    def error(self, message: str) -> None:
        """Emit a timestamped error message to stderr."""
        self._emit_log("FAIL", message)

    @contextmanager
    def _status_spinner(self, message: str) -> Iterator[None]:
        if self.color and self._err_console.is_terminal:
            with self._err_console.status(
                Text.assemble(
                    (f"{self._timestamp()} ", "dim"),
                    ("[RUN] ", "bold cyan"),
                    (message, "cyan"),
                ),
                spinner="dots",
            ):
                yield
        else:
            self._emit_log("INFO", message)
            yield

    def live_status(self, message: str) -> AbstractContextManager[None]:
        """Display an animated Rich spinner on TTY stderr (or plain log when non-TTY)."""
        return self._status_spinner(message)

    def stream_line(self, line: str, *, is_stderr: bool = False) -> None:
        """Stream a live subprocess line immediately without Rich markup mangling."""
        if not line:
            return
        style = "dim red" if (is_stderr and self.color) else None
        self._err_console.print(
            line,
            end="",
            markup=False,
            highlight=False,
            style=style,
        )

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
        """Render final structured command outcome cleanly on stdout."""
        badge_label = "PASS" if ok else "FAIL"
        badge_style = _BADGE_STYLES[badge_label]
        header = Text()
        header.append(f"[{badge_label}]", style=badge_style)
        header.append(f" {command} ", style="bold")
        header.append(f"(exit_code={exit_code})", style="dim")
        self._out_console.print(header)

        if data:
            rows = self._flatten_mapping(data)
            if rows:
                table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0))
                table.add_column("key", style="cyan", no_wrap=True)
                table.add_column("value", overflow="fold")
                for key, value in rows:
                    table.add_row(key, self._format_value(value))
                self._out_console.print(table)

        for warning in warnings:
            warn_line = Text()
            warn_line.append("[WARN]", style=_BADGE_STYLES["WARN"])
            warn_line.append(f" {warning}")
            self._out_console.print(warn_line)

        if error is not None:
            if isinstance(error, Mapping):
                detail = ", ".join(f"{k}={v}" for k, v in error.items() if v is not None)
                text = detail or "Command failed"
            else:
                text = str(error)
            err_line = Text()
            err_line.append("[FAIL]", style=_BADGE_STYLES["FAIL"])
            err_line.append(f" {text}", style="red" if self.color else "")
            self._out_console.print(err_line)

    def _flatten_mapping(
        self,
        mapping: Mapping[str, Any],
        *,
        prefix: str = "",
    ) -> list[tuple[str, Any]]:
        rows: list[tuple[str, Any]] = []
        for key, value in mapping.items():
            label = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, Mapping):
                if not value:
                    rows.append((label, "{}"))
                else:
                    rows.extend(self._flatten_mapping(value, prefix=label))
            elif isinstance(value, (list, tuple)):
                if not value:
                    rows.append((label, "[]"))
                elif all(isinstance(item, Mapping) for item in value):
                    for idx, item in enumerate(value):
                        rows.extend(self._flatten_mapping(item, prefix=f"{label}[{idx}]"))
                else:
                    rows.append((label, ", ".join(str(item) for item in value)))
            else:
                rows.append((label, value))
        return rows

    def _format_value(self, value: Any) -> Text:
        text = str(value)
        lower = text.strip().lower()
        if lower == "stale":
            return Text("[STALE]", style=_BADGE_STYLES["STALE"])
        if lower in {"passed", "true"} and isinstance(value, bool):
            return Text("true", style="green")
        if lower == "false" and isinstance(value, bool):
            return Text("false", style="red")
        if lower == "failed":
            return Text("failed", style="bold red")
        if lower == "passed":
            return Text("passed", style="green")
        return Text(text)


__all__ = ["RichPresenter"]
