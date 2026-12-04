"""Adapter registry, entry-point discovery, and strict option validation helpers."""

from __future__ import annotations

import importlib.metadata
import inspect
from collections.abc import Callable, Mapping
from typing import Any

from devflow.domain.exceptions import ConfigError


def ensure_options_mapping(raw_options: Any, *, context: str) -> Mapping[str, Any]:
    """Validate that ``raw_options`` is a mapping (or ``None`` -> empty dict)."""
    if raw_options is None:
        return {}
    if not isinstance(raw_options, Mapping):
        raise ConfigError(
            f"Expected mapping for {context}, got {type(raw_options).__name__}"
        )
    return raw_options


def reject_unknown_keys(
    data: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    context: str,
) -> None:
    """Raise ``ConfigError`` if ``data`` contains any key outside ``allowed``."""
    unknown = sorted(str(key) for key in data.keys() if key not in allowed)
    if unknown:
        raise ConfigError(f"Unknown option key(s) in {context}: {', '.join(unknown)}")


def require_str(
    value: Any,
    *,
    field: str,
    allow_empty: bool = True,
    allow_whitespace: bool = True,
) -> str:
    """Validate a string option value."""
    if not isinstance(value, str):
        raise ConfigError(f"Expected string for '{field}', got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise ConfigError(f"'{field}' must be a non-empty string")
    if not allow_whitespace and any(ch.isspace() for ch in value):
        raise ConfigError(f"'{field}' must not contain whitespace")
    return value


def require_port(value: Any, *, field: str) -> int:
    """Validate a TCP port integer option in ``1..65535`` (excluding ``bool``)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Expected integer for '{field}', got {type(value).__name__}")
    if value <= 0 or value > 65535:
        raise ConfigError(f"Invalid port for '{field}': {value!r} (expected 1..65535)")
    return value


def _normalize_key(value: str, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Adapter {label} must be a non-empty string.")
    return value.strip().lower()


def _discover_entry_points(kind: str) -> dict[str, importlib.metadata.EntryPoint]:
    group = f"devflow.{kind}"
    eps = importlib.metadata.entry_points(group=group)
    if isinstance(eps, Mapping):
        candidates = eps.get(group, ())
    else:
        candidates = eps
    discovered: dict[str, importlib.metadata.EntryPoint] = {}
    for ep in candidates:
        ep_name = ep.name.strip().lower()
        if ep_name:
            discovered[ep_name] = ep
    return discovered


def _invoke_factory(
    factory: Callable[..., Any],
    options: Mapping[str, Any],
    deps: Mapping[str, Any],
) -> Any:
    sig = inspect.signature(factory)
    params = sig.parameters
    accepts_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    if accepts_var_kw:
        return factory(options=options, **deps)

    call_kwargs: dict[str, Any] = {}
    if "options" in params:
        call_kwargs["options"] = options
    for dep_key, dep_val in deps.items():
        if dep_key in params:
            call_kwargs[dep_key] = dep_val

    if call_kwargs:
        return factory(**call_kwargs)

    positional = [
        param
        for param in params.values()
        if param.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    if positional:
        return factory(options)
    return factory()


class AdapterRegistry:
    """Registry for built-in and entry-point pluggable adapters."""

    def __init__(self) -> None:
        self._factories: dict[str, dict[str, Callable[..., Any]]] = {}

    def register(self, kind: str, name: str, factory: Callable[..., Any]) -> None:
        """Register an adapter factory under ``(kind, name)``."""
        norm_kind = _normalize_key(kind, label="kind")
        norm_name = _normalize_key(name, label="name")
        if not callable(factory):
            raise ConfigError(
                f"Factory for {norm_kind}:{norm_name} must be callable."
            )
        self._factories.setdefault(norm_kind, {})[norm_name] = factory

    def registered_names(self, kind: str) -> tuple[str, ...]:
        """Return sorted registered adapter names for ``kind``."""
        norm_kind = _normalize_key(kind, label="kind")
        return tuple(sorted(self._factories.get(norm_kind, {}).keys()))

    def resolve(
        self,
        kind: str,
        name: str,
        options: Mapping[str, Any] | None = None,
        **deps: Any,
    ) -> Any:
        """Resolve and instantiate an adapter by ``(kind, name)`` and options."""
        norm_kind = _normalize_key(kind, label="kind")
        norm_name = _normalize_key(name, label="name")
        opts = ensure_options_mapping(
            options, context=f"{norm_kind}.{norm_name}.options"
        )

        kind_map = self._factories.get(norm_kind, {})
        factory = kind_map.get(norm_name)

        if factory is None:
            discovered = _discover_entry_points(norm_kind)
            ep = discovered.get(norm_name)
            if ep is not None:
                try:
                    factory = ep.load()
                except Exception as exc:  # pragma: no cover - defensive load guard
                    raise ConfigError(
                        f"Failed to load entry point '{norm_kind}:{norm_name}': {exc}"
                    ) from exc
            else:
                available = sorted(set(kind_map.keys()) | set(discovered.keys()))
                available_label = ", ".join(available) if available else "(none)"
                raise ConfigError(
                    f"Unknown {norm_kind} adapter '{name}'. "
                    f"Registered {norm_kind} adapters: {available_label}"
                )

        return _invoke_factory(factory, opts, deps)


def create_default_registry() -> AdapterRegistry:
    """Create an ``AdapterRegistry`` pre-populated with built-in adapters."""
    from devflow.adapters.build_command import CommandBuildAdapter
    from devflow.adapters.build_remote_ssh import RemoteSshBuildAdapter
    from devflow.adapters.source_git import GitSourceAdapter

    registry = AdapterRegistry()
    registry.register("source", "git", GitSourceAdapter)
    registry.register("build", "command", CommandBuildAdapter)
    registry.register("build", "remote_ssh", RemoteSshBuildAdapter)
    return registry


__all__ = [
    "AdapterRegistry",
    "create_default_registry",
    "ensure_options_mapping",
    "reject_unknown_keys",
    "require_port",
    "require_str",
]
