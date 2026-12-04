"""State persistence port for devflow runs, artifacts, and evidence."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from devflow.domain.models import WorkItemState


@runtime_checkable
class StateStore(Protocol):
    """Port for storing and retrieving work-item workflow state."""

    def run_dir(self, run_id: str) -> Path:
        """Return the directory path for ``run_id``."""
        ...

    def evidence_dir(self, run_id: str) -> Path:
        """Return the evidence directory path for ``run_id``."""
        ...

    def create_run(
        self,
        title: str,
        *,
        run_id: str | None = None,
        project: str = "",
        profile: str = "",
    ) -> WorkItemState:
        """Initialize a new run directory, templates, state, and active pointer."""
        ...

    def load_state(self, run_id: str) -> WorkItemState:
        """Load persisted ``WorkItemState`` for ``run_id``."""
        ...

    def save_state(self, state: WorkItemState) -> Path:
        """Persist ``state`` atomically and return the written path."""
        ...

    def list_runs(self) -> list[WorkItemState]:
        """List all persisted runs in deterministic order."""
        ...

    def get_active_run_id(self) -> str | None:
        """Return the currently active run ID, or ``None`` if unset."""
        ...

    def set_active_run_id(self, run_id: str) -> None:
        """Persist ``run_id`` as the active run."""
        ...

    def write_evidence_json(
        self,
        run_id: str,
        name: str,
        payload: Mapping[str, Any],
    ) -> Path:
        """Write schema-versioned JSON evidence under the run's evidence directory."""
        ...

    def write_artifact_text(
        self,
        run_id: str,
        filename: str,
        content: str,
    ) -> Path:
        """Write a text or markdown artifact inside the run directory."""
        ...


__all__ = ["StateStore"]
