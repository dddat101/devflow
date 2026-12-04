"""Factory for constructing terminal or JSON console presenters."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import TextIO

from devflow.ports.presenter import ConsolePresenter
from devflow.presentation.json_presenter import JsonPresenter
from devflow.presentation.terminal_presenter import TerminalPresenter


def create_presenter(
    *,
    as_json: bool,
    no_color: bool,
    verbose: bool,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> ConsolePresenter:
    """Create the appropriate ``ConsolePresenter`` respecting TTY and ``NO_COLOR``."""
    resolved_stdout = stdout if stdout is not None else sys.stdout
    resolved_stderr = stderr if stderr is not None else sys.stderr

    if as_json:
        return JsonPresenter(resolved_stdout, resolved_stderr, verbose=verbose)

    env_map = os.environ if environ is None else environ
    no_color_env = bool(env_map.get("NO_COLOR", ""))
    isatty_fn = getattr(resolved_stdout, "isatty", None)
    is_tty = bool(isatty_fn()) if callable(isatty_fn) else False
    use_color = (not no_color) and (not no_color_env) and is_tty

    return TerminalPresenter(
        resolved_stdout,
        resolved_stderr,
        color=use_color,
        verbose=verbose,
    )


__all__ = ["create_presenter"]
