"""Atomic filesystem implementation of ``StateStore``."""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from devflow.domain.exceptions import ConfigError
from devflow.domain.models import WorkItemState

_SCHEMA_VERSION = 1


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slugify(text: str, max_len: int = 24) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return cleaned[:max_len].strip("-")


def _validate_segment(value: str, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty string.")
    if value != value.strip():
        raise ConfigError(f"{label} must not have leading or trailing whitespace: {value!r}")
    if "/" in value or "\\" in value or "\x00" in value or value in {".", ".."} or ".." in value:
        raise ConfigError(f"Invalid {label}: {value!r}")
    return value


def _validate_relative_path(filename: str, *, base_dir: Path) -> Path:
    if not isinstance(filename, str) or not filename.strip():
        raise ConfigError("Artifact filename must be a non-empty string.")
    if "\x00" in filename:
        raise ConfigError(f"Invalid artifact filename: {filename!r}")
    rel = Path(filename)
    if rel.is_absolute() or ".." in rel.parts:
        raise ConfigError(f"Artifact filename must stay inside run directory: {filename!r}")
    base_resolved = base_dir.resolve()
    target = (base_dir / rel).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise ConfigError(
            f"Artifact filename escapes run directory: {filename!r}"
        ) from exc
    return base_dir / rel


def _atomic_write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _requirements_template(run_id: str, title: str, project: str, created_at: str) -> str:
    heading = title or run_id
    project_label = project or "default"
    return (
        f"# 01 Requirements: {heading}\n\n"
        f"- Work ID: `{run_id}`\n"
        f"- Project: `{project_label}`\n"
        f"- Created: `{created_at}`\n\n"
        "## Problem Statement\n\n"
        "<!-- Describe the root cause, context, and constraints. -->\n\n"
        "## Acceptance Criteria\n\n"
        "- [ ] Criterion 1\n"
    )


def _plan_template(run_id: str, title: str, created_at: str) -> str:
    heading = title or run_id
    return (
        f"# 02 Implementation Plan: {heading}\n\n"
        f"- Work ID: `{run_id}`\n"
        f"- Created: `{created_at}`\n\n"
        "## Proposed Changes\n\n"
        "<!-- Outline modules, interfaces, and steps. -->\n\n"
        "## Verification Plan\n\n"
        "- [ ] Unit tests\n"
        "- [ ] Integration / target verification\n"
    )


class FileStateStore:
    """Atomic filesystem-backed ``StateStore`` rooted at ``root_dir``."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir)

    @property
    def _runs_dir(self) -> Path:
        return self.root_dir / "runs"

    @property
    def _active_run_path(self) -> Path:
        return self.root_dir / "active_run"

    def run_dir(self, run_id: str) -> Path:
        """Return the directory path for ``run_id``."""
        safe_id = _validate_segment(run_id, label="run_id")
        return self._runs_dir / safe_id

    def evidence_dir(self, run_id: str) -> Path:
        """Return the evidence directory path for ``run_id``."""
        return self.run_dir(run_id) / "evidence"

    def events_path(self, run_id: str | None = None) -> Path:
        """Return the append-only ``events.jsonl`` path for ``run_id`` or project root."""
        if run_id:
            return self.run_dir(run_id) / "events.jsonl"
        return self.root_dir / "events.jsonl"

    def create_run(
        self,
        title: str,
        *,
        run_id: str | None = None,
        project: str = "",
        profile: str = "",
    ) -> WorkItemState:
        """Initialize a new run with state, starter templates, and active pointer."""
        now = _utc_now_iso()
        if run_id is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            slug = _slugify(title)
            suffix = uuid.uuid4().hex[:6]
            resolved_id = f"{stamp}-{slug}-{suffix}" if slug else f"{stamp}-{suffix}"
        else:
            resolved_id = _validate_segment(run_id, label="run_id")

        target_dir = self.run_dir(resolved_id)
        if (target_dir / "state.json").exists():
            raise ConfigError(f"Run already exists: {resolved_id}")

        target_dir.mkdir(parents=True, exist_ok=True)
        self.evidence_dir(resolved_id).mkdir(parents=True, exist_ok=True)

        metadata = (("project", project),) if project else ()
        state = WorkItemState(
            work_id=resolved_id,
            title=title,
            profile=profile,
            created_at=now,
            updated_at=now,
            metadata=metadata,
            schema_version=_SCHEMA_VERSION,
        )
        self.save_state(state)
        self.write_artifact_text(
            resolved_id,
            "01_requirements.md",
            _requirements_template(resolved_id, title, project, now),
        )
        self.write_artifact_text(
            resolved_id,
            "02_plan.md",
            _plan_template(resolved_id, title, now),
        )
        self.set_active_run_id(resolved_id)
        return state

    def load_state(self, run_id: str) -> WorkItemState:
        """Load persisted ``WorkItemState`` for ``run_id``."""
        state_path = self.run_dir(run_id) / "state.json"
        if not state_path.is_file():
            raise ConfigError(f"Run does not exist: {run_id}")
        try:
            raw = state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"Failed to read state for run '{run_id}': {exc}") from exc
        if not isinstance(data, Mapping):
            raise ConfigError(f"Invalid state payload for run '{run_id}': expected object")
        return WorkItemState.from_dict(data)

    def save_state(self, state: WorkItemState) -> Path:
        """Atomically persist ``state`` to ``state.json``."""
        if state.schema_version != _SCHEMA_VERSION:
            raise ConfigError(
                f"Unsupported WorkItemState schema_version: {state.schema_version!r}"
            )
        state_path = self.run_dir(state.work_id) / "state.json"
        payload = state.to_dict()
        payload["schema_version"] = _SCHEMA_VERSION
        encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        return _atomic_write_text(state_path, encoded)

    def list_runs(self) -> list[WorkItemState]:
        """List all persisted runs sorted by creation timestamp then work ID."""
        if not self._runs_dir.is_dir():
            return []
        states: list[WorkItemState] = []
        for entry in sorted(self._runs_dir.iterdir(), key=lambda item: item.name):
            if entry.is_dir() and (entry / "state.json").is_file():
                states.append(self.load_state(entry.name))
        states.sort(key=lambda item: (item.created_at, item.work_id))
        return states

    def get_active_run_id(self) -> str | None:
        """Return the currently active run ID, or ``None`` if unset."""
        if not self._active_run_path.is_file():
            return None
        value = self._active_run_path.read_text(encoding="utf-8").strip()
        return value or None

    def set_active_run_id(self, run_id: str) -> None:
        """Atomically set the active run pointer after verifying the run exists."""
        safe_id = _validate_segment(run_id, label="run_id")
        if not (self.run_dir(safe_id) / "state.json").is_file():
            raise ConfigError(f"Cannot activate unknown run: {safe_id}")
        _atomic_write_text(self._active_run_path, f"{safe_id}\n")

    def write_evidence_json(
        self,
        run_id: str,
        name: str,
        payload: Mapping[str, Any],
    ) -> Path:
        """Atomically write schema-versioned JSON evidence under ``evidence/``."""
        run_path = self.run_dir(run_id)
        if not run_path.is_dir():
            raise ConfigError(f"Run does not exist: {run_id}")
        safe_name = _validate_segment(name, label="evidence name")
        filename = safe_name if safe_name.endswith(".json") else f"{safe_name}.json"

        data = dict(payload)
        if "schema_version" in data and data["schema_version"] != _SCHEMA_VERSION:
            raise ConfigError(
                f"Unsupported evidence schema_version: {data['schema_version']!r}"
            )
        data["schema_version"] = _SCHEMA_VERSION

        ev_dir = self.evidence_dir(run_id)
        ev_dir.mkdir(parents=True, exist_ok=True)
        target = ev_dir / filename
        encoded = json.dumps(data, indent=2, sort_keys=True) + "\n"
        return _atomic_write_text(target, encoded)

    def write_artifact_text(
        self,
        run_id: str,
        filename: str,
        content: str,
    ) -> Path:
        """Atomically write a text artifact inside the run directory."""
        run_path = self.run_dir(run_id)
        if not run_path.is_dir():
            raise ConfigError(f"Run does not exist: {run_id}")
        target = _validate_relative_path(filename, base_dir=run_path)
        return _atomic_write_text(target, content)


__all__ = ["FileStateStore"]
