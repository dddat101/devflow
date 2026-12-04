"""Frozen configuration models for devflow."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from devflow.domain.exceptions import ConfigError
from devflow.domain.stages import Stage


def _freeze_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(value, MappingProxyType):
        return value
    frozen: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, Mapping):
            frozen[str(key)] = _freeze_mapping(item)
        else:
            frozen[str(key)] = item
    return MappingProxyType(frozen)


def _empty_mapping() -> Mapping[str, Any]:
    return MappingProxyType({})


def _empty_suites() -> Mapping[str, AdapterSectionConfig]:
    return MappingProxyType({})


@dataclass(frozen=True)
class ProjectConfig:
    """Top-level project identity metadata."""

    name: str = ""
    profile: str = "default"
    description: str = ""


@dataclass(frozen=True)
class WorkflowConfig:
    """Workflow storage and gate approval configuration."""

    state_dir: str = ".devflow"
    require_approval: tuple[str, ...] = ("analyze", "plan")

    def required_stages(self) -> tuple[Stage, ...]:
        """Return ``require_approval`` entries parsed as ``Stage`` enum values."""
        return tuple(Stage(item) for item in self.require_approval)


@dataclass(frozen=True)
class AdapterSectionConfig:
    """Configuration for a pluggable stage adapter or renderer."""

    adapter: str
    enabled: bool = True
    options: Mapping[str, Any] = field(default_factory=_empty_mapping)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", _freeze_mapping(self.options))


@dataclass(frozen=True)
class VerifyConfig:
    """Verification stage configuration with optional named suites."""

    adapter: str = "command"
    enabled: bool = True
    options: Mapping[str, Any] = field(default_factory=_empty_mapping)
    default_suite: str = ""
    suites: Mapping[str, AdapterSectionConfig] = field(default_factory=_empty_suites)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", _freeze_mapping(self.options))
        if not isinstance(self.suites, MappingProxyType):
            object.__setattr__(
                self,
                "suites",
                MappingProxyType({str(k): v for k, v in self.suites.items()}),
            )

    def enabled_suites(self) -> tuple[tuple[str, AdapterSectionConfig], ...]:
        """Return ``(name, config)`` pairs for all enabled verification suites."""
        return tuple((name, cfg) for name, cfg in self.suites.items() if cfg.enabled)

    def resolve_suite(self, suite_name: str | None = None) -> tuple[str, AdapterSectionConfig]:
        """Resolve a target suite by explicit name, ``default_suite``, or fallback."""
        if not self.suites:
            if suite_name:
                raise ConfigError(f"Unknown verify suite: '{suite_name}'")
            return (
                "default",
                AdapterSectionConfig(
                    adapter=self.adapter,
                    enabled=self.enabled,
                    options=self.options,
                ),
            )

        target = suite_name if suite_name else self.default_suite
        if target:
            if target not in self.suites:
                raise ConfigError(f"Unknown verify suite: '{target}'")
            return (target, self.suites[target])

        enabled = self.enabled_suites()
        if not enabled:
            raise ConfigError("No enabled verify suites configured.")
        return enabled[0]


@dataclass(frozen=True)
class DevflowConfig:
    """Complete immutable devflow configuration."""

    schema_version: int = 1
    project_root: Path = field(default_factory=lambda: Path("."))
    project: ProjectConfig = field(default_factory=ProjectConfig)
    workflow: WorkflowConfig = field(default_factory=WorkflowConfig)
    source: AdapterSectionConfig = field(
        default_factory=lambda: AdapterSectionConfig(adapter="git", enabled=True)
    )
    build: AdapterSectionConfig = field(
        default_factory=lambda: AdapterSectionConfig(adapter="command", enabled=True)
    )
    deploy: AdapterSectionConfig = field(
        default_factory=lambda: AdapterSectionConfig(adapter="noop", enabled=False)
    )
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    report: AdapterSectionConfig = field(
        default_factory=lambda: AdapterSectionConfig(adapter="markdown", enabled=True)
    )


__all__ = [
    "AdapterSectionConfig",
    "DevflowConfig",
    "ProjectConfig",
    "VerifyConfig",
    "WorkflowConfig",
]
