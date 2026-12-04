"""Shared internal helpers for devflow application services."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timezone
from typing import Any

from devflow.domain.exceptions import ConfigError
from devflow.domain.stages import Stage
from devflow.ports.presenter import ConsolePresenter
from devflow.ports.store import StateStore

_UNSAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")


class NullPresenter:
    """No-op ``ConsolePresenter`` used when callers omit a presenter."""

    def step(self, message: str) -> None:
        del message

    def info(self, message: str) -> None:
        del message

    def warn(self, message: str) -> None:
        del message

    def error(self, message: str) -> None:
        del message

    def live_status(self, message: str) -> AbstractContextManager[None]:
        del message
        return nullcontext()

    def stream_line(self, line: str, *, is_stderr: bool = False) -> None:
        del line, is_stderr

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
        del command, ok, exit_code, data, warnings, error


def ensure_presenter(presenter: ConsolePresenter | None) -> ConsolePresenter:
    """Return ``presenter`` or a no-op ``NullPresenter``."""
    return presenter if presenter is not None else NullPresenter()


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp at second precision."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_file_stamp() -> str:
    """Return a filesystem-safe UTC timestamp with microsecond uniqueness."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")


def safe_segment(value: str, *, fallback: str = "item") -> str:
    """Sanitize a string into a safe single filename/directory segment."""
    cleaned = _UNSAFE_SEGMENT_RE.sub("_", value.strip()).strip("._-")
    if not cleaned or ".." in cleaned:
        return fallback
    return cleaned


def parse_stage(stage: Stage | str) -> Stage:
    """Parse a ``Stage`` enum or stage name string, raising ``ConfigError`` on mismatch."""
    if isinstance(stage, Stage):
        return stage
    if not isinstance(stage, str):
        raise ConfigError(f"Expected stage name string or Stage, got {type(stage).__name__}")
    normalized = stage.strip().lower()
    try:
        return Stage(normalized)
    except ValueError as exc:
        valid = ", ".join(item.value for item in Stage)
        raise ConfigError(f"Unknown stage '{stage}'; expected one of: {valid}") from exc


def resolve_run_id(
    store: StateStore,
    run_id: str | None,
    *,
    required: bool,
) -> str | None:
    """Resolve an explicit or active run ID, validating existence if resolved."""
    if run_id is not None:
        cleaned = run_id.strip()
        if not cleaned:
            raise ConfigError("Run ID must not be empty when explicitly specified.")
        store.load_state(cleaned)
        return cleaned

    active = store.get_active_run_id()
    if active is None:
        if required:
            raise ConfigError(
                "No active run selected. Create one with 'run create' or specify '--run <id>'."
            )
        return None
    store.load_state(active)
    return active


def invoke_with_supported_kwargs(
    fn: Callable[..., Any],
    *positional: Any,
    optional_kwargs: Mapping[str, Any] | None = None,
    **required_kwargs: Any,
) -> Any:
    """Call ``fn`` passing required kwargs and only accepted optional kwargs."""
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    call_kwargs = dict(required_kwargs)
    if optional_kwargs:
        for key, value in optional_kwargs.items():
            if accepts_var_kw or key in params:
                call_kwargs[key] = value
    return fn(*positional, **call_kwargs)


def accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    """Return whether ``fn`` accepts keyword parameter ``name`` or ``**kwargs``."""
    sig = inspect.signature(fn)
    params = sig.parameters
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
