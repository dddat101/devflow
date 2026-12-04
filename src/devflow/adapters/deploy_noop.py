"""No-op deploy adapter for projects that do not require target deployment."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.adapters.registry import ensure_options_mapping, reject_unknown_keys
from devflow.domain.models import DeployResult
from devflow.ports.runner import CommandRunner

_ALLOWED_NOOP_OPTIONS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class NoopDeployOptions:
    """Validated empty options for ``NoopDeployAdapter``."""


class NoopDeployAdapter:
    """``DeployAdapter`` that succeeds immediately without running any command."""

    name: str = "noop"

    def __init__(
        self,
        options: Mapping[str, Any] | NoopDeployOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, NoopDeployOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = NoopDeployOptions()

        self.runner = runner
        self._project_root = Path(project_root) if project_root is not None else Path(".")

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> NoopDeployOptions:
        """Strictly reject any unknown keys in ``deploy.noop.options``."""
        data = ensure_options_mapping(raw_options, context="deploy.noop.options")
        reject_unknown_keys(data, _ALLOWED_NOOP_OPTIONS, context="deploy.noop.options")
        return NoopDeployOptions()

    def deploy(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        target: str | None = None,
        dry_run: bool = False,
        image: str | Path | None = None,
    ) -> DeployResult:
        """Return a successful no-op ``DeployResult`` without executing commands."""
        del project_root
        if options is not None and not isinstance(options, NoopDeployOptions):
            self.validate_options(options)

        effective_target = (
            str(target)
            if target is not None and str(target).strip()
            else (str(image) if image is not None and str(image).strip() else "noop")
        )
        summary = "Dry-run no-op deploy skipped" if dry_run else "No-op deploy skipped"
        return DeployResult(
            target=effective_target,
            host="localhost",
            succeeded=True,
            duration_seconds=0.0,
            deployed_paths=(),
            summary=summary,
            log_path=None,
        )


__all__ = ["NoopDeployAdapter", "NoopDeployOptions"]
