"""Unit tests for atomic FileStateStore and StateStore protocol compliance."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from devflow.domain.exceptions import ConfigError
from devflow.domain.models import EvidenceRef, Stage, StageStatus, WorkItemState
from devflow.domain.stages import StagePolicy
from devflow.infra.store import FileStateStore
from devflow.ports.store import StateStore


def test_file_state_store_creates_run_templates_and_tracks_active_run(tmp_path: Path) -> None:
    store = FileStateStore(tmp_path / ".devflow")
    assert isinstance(store, StateStore)
    assert store.get_active_run_id() is None

    state = store.create_run(
        "Fix packet drop in ingress queue",
        run_id="WI-001",
        project="net-agent",
    )

    assert state.work_id == "WI-001"
    assert state.title == "Fix packet drop in ingress queue"
    assert state.schema_version == 1
    assert dict(state.metadata).get("project") == "net-agent"
    assert all(record.status == StageStatus.PENDING for record in state.stages.values())

    run_dir = store.run_dir("WI-001")
    evidence_dir = store.evidence_dir("WI-001")
    state_file = run_dir / "state.json"
    req_file = run_dir / "01_requirements.md"
    plan_file = run_dir / "02_plan.md"
    active_file = (tmp_path / ".devflow") / "active_run"

    assert run_dir.is_dir()
    assert evidence_dir.is_dir()
    assert state_file.is_file()
    assert req_file.is_file()
    assert plan_file.is_file()
    assert active_file.is_file()

    assert store.get_active_run_id() == "WI-001"
    assert active_file.read_text(encoding="utf-8").strip() == "WI-001"

    req_text = req_file.read_text(encoding="utf-8")
    plan_text = plan_file.read_text(encoding="utf-8")
    assert "WI-001" in req_text
    assert "Fix packet drop in ingress queue" in req_text
    assert "WI-001" in plan_text

    payload = json.loads(state_file.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["work_id"] == "WI-001"


def test_file_state_store_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    root = tmp_path / ".devflow"
    store = FileStateStore(root)
    state = store.create_run("Atomic write check", run_id="WI-002")

    updated = StagePolicy.record_execution_evidence(
        state,
        Stage.DEVELOP,
        evidence=EvidenceRef(kind="build", summary="compiled target", path="evidence/build.json"),
        passed=True,
        now_iso="2026-12-04T05:00:00+00:00",
    )
    saved_path = store.save_state(updated)
    evidence_path = store.write_evidence_json(
        "WI-002",
        "build",
        {"target": "agent", "succeeded": True},
    )
    artifact_path = store.write_artifact_text(
        "WI-002",
        "05_acceptance_report.md",
        "# Acceptance Report\n\nAll checks passed.\n",
    )

    assert saved_path.is_file()
    assert evidence_path.parent == store.evidence_dir("WI-002")
    assert evidence_path.name == "build.json"
    assert artifact_path.read_text(encoding="utf-8").startswith("# Acceptance Report")

    state_json = json.loads(saved_path.read_text(encoding="utf-8"))
    evidence_json = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert state_json["schema_version"] == 1
    assert evidence_json["schema_version"] == 1
    assert evidence_json["target"] == "agent"

    reloaded = store.load_state("WI-002")
    assert reloaded == updated

    temp_files = list(root.rglob("*.tmp"))
    assert temp_files == []


def test_file_state_store_lists_runs_and_switches_active_run(tmp_path: Path) -> None:
    store = FileStateStore(tmp_path / ".devflow")
    first = store.create_run("First task", run_id="WI-010")
    second = store.create_run("Second task")

    assert second.work_id != first.work_id
    assert store.get_active_run_id() == second.work_id

    runs = store.list_runs()
    run_ids = {item.work_id for item in runs}
    assert run_ids == {first.work_id, second.work_id}

    store.set_active_run_id(first.work_id)
    assert store.get_active_run_id() == first.work_id


def test_file_state_store_rejects_invalid_paths_and_corrupt_state(tmp_path: Path) -> None:
    store = FileStateStore(tmp_path / ".devflow")
    store.create_run("Valid run", run_id="WI-020")

    with pytest.raises(ConfigError):
        store.load_state("DOES-NOT-EXIST")

    with pytest.raises(ConfigError):
        store.set_active_run_id("DOES-NOT-EXIST")

    with pytest.raises(ConfigError):
        store.create_run("Duplicate", run_id="WI-020")

    with pytest.raises(ConfigError):
        store.run_dir("../escape")

    with pytest.raises(ConfigError):
        store.write_artifact_text("WI-020", "../outside.txt", "nope")

    with pytest.raises(ConfigError):
        store.write_evidence_json("WI-020", "../bad", {"ok": True})

    with pytest.raises(ConfigError):
        store.write_evidence_json("WI-020", "bad_ver", {"schema_version": 2})

    state_file = store.run_dir("WI-020") / "state.json"
    state_file.write_text("{not-valid-json", encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load_state("WI-020")
