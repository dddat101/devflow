"""Adapter registry, entry-point discovery, and strict option validation helpers."""

from __future__ import annotations

import importlib.metadata
import inspect
import math
import re
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any

import yaml

from devflow.domain.exceptions import ConfigError
from devflow.domain.models import EnvOptionValue

_ASCII_INT_RE = re.compile(r"^[+-]?\d+$", re.ASCII)
_ENV_BOOL_TRUE: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_ENV_BOOL_FALSE: frozenset[str] = frozenset({"0", "false", "no", "off"})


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
    return str(value) if type(value) is not str else value


def require_port(value: Any, *, field: str) -> int:
    """Validate a TCP port integer option in ``1..65535`` (coercing ``EnvOptionValue`` only)."""
    if isinstance(value, EnvOptionValue):
        stripped = value.strip()
        if not _ASCII_INT_RE.match(stripped):
            raise ConfigError(f"Expected integer for '{field}', got {str(value)!r}")
        port = int(stripped)
    else:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"Expected integer for '{field}', got {type(value).__name__}")
        port = value
    if port <= 0 or port > 65535:
        raise ConfigError(f"Invalid port for '{field}': {port!r} (expected 1..65535)")
    return port


def require_bool(value: Any, *, field: str) -> bool:
    """Validate a strict boolean option value (coercing ``EnvOptionValue`` only)."""
    if isinstance(value, EnvOptionValue):
        normalized = value.strip().lower()
        if normalized in _ENV_BOOL_TRUE:
            return True
        if normalized in _ENV_BOOL_FALSE:
            return False
        raise ConfigError(f"Invalid boolean value for '{field}': {str(value)!r}")
    if not isinstance(value, bool):
        raise ConfigError(f"Expected boolean for '{field}', got {type(value).__name__}")
    return value


def require_positive_float(value: Any, *, field: str) -> float:
    """Validate a finite positive numeric option (coercing ``EnvOptionValue`` only)."""
    if isinstance(value, EnvOptionValue):
        stripped = value.strip()
        if not stripped or "_" in stripped:
            raise ConfigError(f"Expected number for '{field}', got {str(value)!r}")
        try:
            numeric = float(stripped)
        except ValueError as exc:
            raise ConfigError(f"Expected number for '{field}', got {str(value)!r}") from exc
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"Expected number for '{field}', got {type(value).__name__}")
        numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ConfigError(f"'{field}' must be a finite number > 0, got {numeric!r}")
    return numeric


def require_choice(
    value: Any,
    allowed: frozenset[str],
    *,
    field: str,
) -> str:
    """Validate a string option belonging to a fixed set of choices."""
    choice = require_str(value, field=field, allow_empty=False)
    if choice not in allowed:
        raise ConfigError(
            f"Invalid value {choice!r} for '{field}'; expected one of {sorted(allowed)}."
        )
    return choice


def require_str_tuple(
    value: Any,
    *,
    field: str,
    allow_empty_item: bool = True,
) -> tuple[str, ...]:
    """Validate a sequence of strings option into a tuple (coercing ``EnvOptionValue`` only)."""
    if value is None:
        return ()
    raw_seq: Sequence[Any]
    if isinstance(value, EnvOptionValue):
        stripped = value.strip()
        if not stripped:
            return ()
        if stripped.startswith("["):
            try:
                parsed = yaml.safe_load(stripped)
            except yaml.YAMLError as exc:
                raise ConfigError(
                    f"Invalid list syntax for '{field}': {str(value)!r}"
                ) from exc
            if not isinstance(parsed, list):
                raise ConfigError(
                    f"Expected list of strings for '{field}', got {type(parsed).__name__}"
                )
            raw_seq = parsed
        else:
            raw_seq = [item.strip() for item in stripped.split(",") if item.strip()]
    else:
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise ConfigError(f"Expected list of strings for '{field}', got {type(value).__name__}")
        raw_seq = value

    items: list[str] = []
    for idx, item in enumerate(raw_seq):
        if not isinstance(item, str):
            raise ConfigError(
                f"Expected string at '{field}[{idx}]', got {type(item).__name__}"
            )
        if not allow_empty_item and not item.strip():
            raise ConfigError(f"'{field}[{idx}]' must be a non-empty string")
        items.append(str(item) if type(item) is not str else item)
    return tuple(items)


def require_str_mapping(value: Any, *, field: str) -> Mapping[str, str]:
    """Validate a mapping of ``non-empty str -> str`` (coercing ``EnvOptionValue`` only)."""
    if value is None:
        return MappingProxyType({})
    if isinstance(value, EnvOptionValue):
        stripped = value.strip()
        if not stripped:
            return MappingProxyType({})
        try:
            parsed = yaml.safe_load(stripped)
        except yaml.YAMLError as exc:
            raise ConfigError(
                f"Invalid mapping syntax for '{field}': {str(value)!r}"
            ) from exc
        if not isinstance(parsed, Mapping):
            raise ConfigError(
                f"Expected mapping for '{field}', got {type(parsed).__name__}"
            )
        value = parsed
    if not isinstance(value, Mapping):
        raise ConfigError(f"Expected mapping for '{field}', got {type(value).__name__}")
    clean: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip():
            raise ConfigError(f"Keys in '{field}' must be non-empty strings.")
        if not isinstance(v, str):
            raise ConfigError(
                f"Values in '{field}' must be strings, got {type(v).__name__} for '{k}'."
            )
        clean[str(k)] = str(v)
    return MappingProxyType(clean)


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
    from devflow.adapters.deploy_command import CommandDeployAdapter
    from devflow.adapters.deploy_netlab_dut import NetlabDutDeployAdapter
    from devflow.adapters.deploy_noop import NoopDeployAdapter
    from devflow.adapters.report_standard import StandardReportRenderer
    from devflow.adapters.source_git import GitSourceAdapter
    from devflow.adapters.verify_command import CommandVerifyAdapter
    from devflow.adapters.verify_netlab import NetlabVerifyAdapter
    from devflow.adapters.verify_pytest import PytestVerifyAdapter

    registry = AdapterRegistry()
    registry.register("source", "git", GitSourceAdapter)
    registry.register("build", "command", CommandBuildAdapter)
    registry.register("build", "remote_ssh", RemoteSshBuildAdapter)
    registry.register("deploy", "noop", NoopDeployAdapter)
    registry.register("deploy", "command", CommandDeployAdapter)
    registry.register("deploy", "netlab_dut", NetlabDutDeployAdapter)
    registry.register("verify", "command", CommandVerifyAdapter)
    registry.register("verify", "pytest", PytestVerifyAdapter)
    registry.register("verify", "netlab", NetlabVerifyAdapter)
    registry.register("report", "standard", StandardReportRenderer)
    registry.register("report", "markdown", StandardReportRenderer)
    return registry


__all__ = [
    "AdapterRegistry",
    "create_default_registry",
    "ensure_options_mapping",
    "reject_unknown_keys",
    "require_bool",
    "require_choice",
    "require_port",
    "require_positive_float",
    "require_str",
    "require_str_mapping",
    "require_str_tuple",
]
