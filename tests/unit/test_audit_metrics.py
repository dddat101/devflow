"""Unit and CLI integration tests for events.jsonl audit log, git drift, and devflow metrics."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest
import yaml

from devflow.cli.main import main
from devflow.infra.audit import (
    GitFingerprint,
    append_event,
    compute_drift,
    compute_metrics,
    probe_git_fingerprint,
    read_events,
)
from devflow.infra.runner import FakeCommandRunner
from devflow.ports.runner import CommandResult


def _init_git_repo(repo: Path) -> str:
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        check=True,
        capture_output=True,
    )
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _write_project_config(proj: Path) -> None:
    cfg = {
        "schema_version": 1,
        "project": {"name": "audit-proj", "profile": "default"},
        "workflow": {"state_dir": ".devflow", "require_approval": ["analyze", "plan"]},
        "source": {"adapter": "git", "enabled": True, "options": {"repo_path": "."}},
        "build": {
            "adapter": "command",
            "enabled": True,
            "options": {"cwd": ".", "build_cmd_template": "echo build-ok"},
        },
        "deploy": {"adapter": "noop", "enabled": False, "options": {}},
        "verify": {
            "adapter": "command",
            "enabled": True,
            "options": {"cwd": ".", "cmd_template": "echo verify-ok"},
        },
        "report": {"adapter": "standard", "enabled": True, "options": {"formats": ["markdown", "json"]}},
    }
    (proj / "devflow.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


def test_append_and_read_events_skips_corrupt_lines(tmp_path: Path) -> None:
    ev_path = tmp_path / "events.jsonl"
    append_event(ev_path, {"command": "build", "exit_code": 0, "duration_ms": 12.5, "actor": "agent"})
    with ev_path.open("a", encoding="utf-8") as fh:
        fh.write("\n{not valid json\n")
    append_event(ev_path, {"command": "verify", "exit_code": 1, "duration_ms": 40.0, "actor": "human"})

    events = read_events(ev_path)
    assert len(events) == 2
    assert events[0]["schema_version"] == 1
    assert events[0]["command"] == "build"
    assert events[1]["command"] == "verify"


def test_probe_git_fingerprint_tracks_clean_dirty_and_head(tmp_path: Path) -> None:
    non_repo = tmp_path / "plain"
    non_repo.mkdir()
    assert probe_git_fingerprint(non_repo).is_repo is False

    repo = tmp_path / "repo"
    repo.mkdir()
    head1 = _init_git_repo(repo)
    fp_clean = probe_git_fingerprint(repo)
    assert fp_clean.is_repo is True
    assert fp_clean.head == head1
    assert fp_clean.dirty is False

    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    fp_dirty = probe_git_fingerprint(repo)
    assert fp_dirty.dirty is True
    assert fp_dirty.changed_files == 1


def test_compute_drift_and_metrics_unit() -> None:
    events = [
        {
            "ts": "2026-12-19T10:00:00+00:00",
            "command": "stage start",
            "stage": "analyze",
            "actor": "agent",
            "exit_code": 0,
            "duration_ms": 10.0,
        },
        {
            "ts": "2026-12-19T10:02:00+00:00",
            "command": "build",
            "actor": "agent",
            "exit_code": 1,
            "duration_ms": 100.0,
            "git_head": "aaa1111",
            "git_dirty": False,
        },
        {
            "ts": "2026-12-19T10:03:00+00:00",
            "command": "build",
            "actor": "agent",
            "exit_code": 0,
            "duration_ms": 120.0,
            "git_head": "aaa1111",
            "git_dirty": False,
        },
        {
            "ts": "2026-12-19T10:04:00+00:00",
            "command": "verify",
            "actor": "agent",
            "exit_code": 0,
            "duration_ms": 200.0,
            "git_head": "aaa1111",
            "git_dirty": False,
        },
        {
            "ts": "2026-12-19T10:05:00+00:00",
            "command": "report generate",
            "actor": "agent",
            "exit_code": 3,
            "duration_ms": 15.0,
            "git_head": "aaa1111",
            "git_dirty": False,
        },
    ]

    same_git = GitFingerprint(is_repo=True, head="aaa1111", branch="main", dirty=False, changed_files=0)
    m = compute_metrics(events, run_id="WI-T", current_git=same_git)
    assert m["total_events"] == 5
    assert m["span_seconds"] == 300.0
    assert m["gate_blocks"] == 1
    assert m["build"]["runs"] == 2
    assert m["build"]["first_pass"] is False
    assert m["build"]["retries"] == 1
    assert m["verify"]["first_pass"] is True
    assert m["drift"]["drifted"] is False

    moved_git = GitFingerprint(is_repo=True, head="bbb2222", branch="main", dirty=False, changed_files=0)
    d_moved = compute_drift(events, current_git=moved_git)
    assert d_moved["drifted"] is True
    assert any("aaa1111 -> bbb2222" in r for r in d_moved["reasons"])


def test_cli_records_events_metrics_and_detects_post_verify_git_drift(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    _init_git_repo(proj)
    _write_project_config(proj)
    monkeypatch.setenv("DEVFLOW_ACTOR", "agent")

    # Add devflow.yaml to git so repo is clean
    subprocess.run(["git", "-C", str(proj), "add", "devflow.yaml"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(proj), "commit", "-m", "add devflow"], check=True, capture_output=True)

    # Schema exposes metrics command and --actor flag
    assert main(["schema", "--json"]) == 0
    schema_payload = json.loads(capsys.readouterr().out)
    assert "metrics" in schema_payload["data"]["commands"]
    assert "--actor" in schema_payload["data"]["global_flags"]

    # Create run & approve analyze/plan
    assert main(["--project-root", str(proj), "run", "create", "Audit test", "--id", "WI-AUD", "--json"]) == 0
    capsys.readouterr()

    # Dry-run must NOT write to events.jsonl
    ev_file = proj / ".devflow" / "runs" / "WI-AUD" / "events.jsonl"
    before_count = len(read_events(ev_file))
    assert main(["--project-root", str(proj), "--dry-run", "build", "--json"]) == 0
    capsys.readouterr()
    assert len(read_events(ev_file)) == before_count

    for st in ("analyze", "plan"):
        assert main(["--project-root", str(proj), "stage", "submit", st, "--json"]) == 0
        capsys.readouterr()
        assert main(["--project-root", str(proj), "--actor", "human", "stage", "approve", st, "--by", "lead", "--json"]) == 0
        capsys.readouterr()

    # Build succeeds
    build_runner = FakeCommandRunner([CommandResult(argv=("echo",), returncode=0, stdout="ok")])
    assert main(["--project-root", str(proj), "build", "--json"], runner=build_runner) == 0
    capsys.readouterr()

    # Verify fails once, then passes on retry
    fail_runner = FakeCommandRunner([CommandResult(argv=("echo",), returncode=1, stderr="boom")])
    assert main(["--project-root", str(proj), "verify", "--json"], runner=fail_runner) == 1
    capsys.readouterr()

    ok_runner = FakeCommandRunner([CommandResult(argv=("echo",), returncode=0, stdout="pass")])
    assert main(["--project-root", str(proj), "verify", "--json"], runner=ok_runner) == 0
    capsys.readouterr()

    # Generate report -> clean, no drift
    assert main(["--project-root", str(proj), "report", "generate", "--json"]) == 0
    capsys.readouterr()

    md_text = (proj / ".devflow" / "runs" / "WI-AUD" / "05_acceptance_report.md").read_text(encoding="utf-8")
    json_doc = json.loads(
        (proj / ".devflow" / "runs" / "WI-AUD" / "05_acceptance_report.json").read_text(encoding="utf-8")
    )
    assert "## Workflow Metrics & Drift" in md_text
    assert json_doc["metrics"]["verify"]["first_pass"] is False
    assert json_doc["metrics"]["verify"]["retries"] == 1
    assert json_doc["metrics"]["drift"]["drifted"] is False
    assert json_doc["metrics"]["actor_counts"]["agent"] >= 4
    assert json_doc["metrics"]["actor_counts"]["human"] == 2

    # Mutate repo AFTER passing verify -> metrics & run show MUST detect drift
    (proj / "app.py").write_text("print('v2-after-verify')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(proj), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(proj), "commit", "-m", "post verify change"], check=True, capture_output=True)

    assert main(["--project-root", str(proj), "metrics", "--json"]) == 0
    metrics_out = json.loads(capsys.readouterr().out)["data"]
    assert metrics_out["drift"]["drifted"] is True
    assert metrics_out["scope"] == "run"

    assert main(["--project-root", str(proj), "run", "show", "--json"]) == 0
    show_out = json.loads(capsys.readouterr().out)["data"]
    assert show_out["drift"]["drifted"] is True

    # --all aggregates across runs
    assert main(["--project-root", str(proj), "metrics", "--all", "--json"]) == 0
    all_out = json.loads(capsys.readouterr().out)["data"]
    assert all_out["scope"] == "all"
    assert all_out["run_count"] == 1
