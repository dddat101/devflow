"""Pluggable stage adapter and report renderer protocols."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from devflow.domain.models import (
    AcceptanceReport,
    BuildResult,
    DeployResult,
    SourceStatus,
    TriageFinding,
    VerifyResult,
)


@runtime_checkable
class SourceAdapter(Protocol):
    """Adapter port for inspecting source repositories and collecting triage."""

    name: str

    def validate_options(self, raw_options: Mapping[str, Any]) -> Any:
        """Validate and normalize adapter-specific options."""
        ...

    def inspect_status(self, project_root: Path, options: Mapping[str, Any]) -> SourceStatus:
        """Inspect source workspace status."""
        ...

    def collect_triage(
        self,
        project_root: Path,
        options: Mapping[str, Any],
    ) -> Sequence[TriageFinding]:
        """Collect structured triage findings from the source workspace."""
        ...


@runtime_checkable
class BuildAdapter(Protocol):
    """Adapter port for executing project builds."""

    name: str

    def validate_options(self, raw_options: Mapping[str, Any]) -> Any:
        """Validate and normalize adapter-specific options."""
        ...

    def build(
        self,
        project_root: Path,
        options: Mapping[str, Any],
        *,
        target: str | None = None,
        dry_run: bool = False,
    ) -> BuildResult:
        """Execute or dry-run a build and return a ``BuildResult``."""
        ...


@runtime_checkable
class DeployAdapter(Protocol):
    """Adapter port for deploying built artifacts to a target environment."""

    name: str

    def validate_options(self, raw_options: Mapping[str, Any]) -> Any:
        """Validate and normalize adapter-specific options."""
        ...

    def deploy(
        self,
        project_root: Path,
        options: Mapping[str, Any],
        *,
        target: str | None = None,
        dry_run: bool = False,
    ) -> DeployResult:
        """Execute or dry-run a deployment and return a ``DeployResult``."""
        ...


@runtime_checkable
class VerifyAdapter(Protocol):
    """Adapter port for running verification suites."""

    name: str

    def validate_options(self, raw_options: Mapping[str, Any]) -> Any:
        """Validate and normalize adapter-specific options."""
        ...

    def verify(
        self,
        project_root: Path,
        options: Mapping[str, Any],
        *,
        suite: str = "",
        dry_run: bool = False,
    ) -> VerifyResult:
        """Execute or dry-run a verification suite and return a ``VerifyResult``."""
        ...


@runtime_checkable
class ReportRenderer(Protocol):
    """Port for rendering acceptance reports to text formats."""

    name: str

    def validate_options(self, raw_options: Mapping[str, Any]) -> Any:
        """Validate and normalize renderer-specific options."""
        ...

    def render(self, report: AcceptanceReport, options: Mapping[str, Any]) -> str:
        """Render ``report`` into a formatted string."""
        ...


__all__ = [
    "BuildAdapter",
    "DeployAdapter",
    "ReportRenderer",
    "SourceAdapter",
    "VerifyAdapter",
]
