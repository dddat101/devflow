"""End-to-end dry-run integration tests for devflow 5-stage and multi-suite workflows."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from devflow.cli.main import main

_ANSI_ESC = "\x1b"


def _parse_single_json_stdout(raw_stdout: str) -> dict[str, Any]:
    assert _ANSI_ESC not in raw_stdout, f"Unexpected ANSI escape in stdout: {raw_stdout!r}"
    stripped = raw_stdout.strip()
    assert stripped, "Expected JSON payload on stdout, got empty output."
    payload = json.loads(stripped)
    assert isinstance(payload, dict)
    assert payload["schema_version"] == 1
    return payload


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    *,
    expected_rc: int = 0,
) -> dict[str, Any]:
    rc = main(argv)
    captured = capsys.readouterr()
    assert rc == expected_rc, (
        f"Command {argv!r} exited {rc} (expected {expected_rc}); "
        f"out={captured.out!r}, err={captured.err!r}"
    )
    payload = _parse_single_json_stdout(captured.out)
    assert payload["exit_code"] == expected_rc
    assert payload["ok"] is (expected_rc == 0)
    return payload


def test_end_to_end_firmware_netlab_5_stage_and_pipeline_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_dir = tmp_path / "gateway-workspace"
    proj_dir.mkdir()
    monkeypatch.chdir(proj_dir)

    # 1. Initialize firmware-netlab project config
    init_p = _run_cli_json(capsys, ["init", "--preset", "firmware-netlab", "--json"])
    assert init_p["command"] == "init"
    assert init_p["data"]["preset"] == "firmware-netlab"
    cfg_path = proj_dir / "devflow.yaml"
    assert cfg_path.is_file()
    cfg_path.read_text(encoding="utf-8").encode("ascii")

    # 2. Create and activate work-item run
    create_p = _run_cli_json(
        capsys,
        ["run", "create", "Firmware release validation", "--id", "WI-DRY-01", "--json"],
    )
    assert create_p["command"] == "run create"
    assert create_p["data"]["run_id"] == "WI-DRY-01"
    run_dir = Path(create_p["data"]["run_dir"])
    assert (run_dir / "state.json").is_file()
    assert (run_dir / "01_requirements.md").is_file()
    assert (run_dir / "02_plan.md").is_file()

    # 3. Inspect status in dry-run mode (no evidence file side effects)
    status_p = _run_cli_json(capsys, ["status", "--dry-run", "--json"])
    assert status_p["command"] == "status"
    status_data = status_p["data"]
    assert status_data["dry_run"] is True
    assert status_data["run_id"] == "WI-DRY-01"
    status_cmds = status_data["dry_run_commands"]
    assert any("git rev-parse" in cmd for cmd in status_cmds)
    assert any("netlab" in cmd and "dut probe" in cmd and "--dry-run" in cmd for cmd in status_cmds)
    assert not list((run_dir / "evidence").glob("status_*.json"))

    # 4. Run full status -> build -> deploy -> verify pipeline in dry-run mode
    pipe_p = _run_cli_json(capsys, ["pipeline", "--dry-run", "--json"])
    assert pipe_p["command"] == "pipeline"
    pipe_data = pipe_p["data"]
    assert pipe_data["succeeded"] is True
    assert pipe_data["dry_run"] is True
    assert pipe_data["aborted_at"] is None
    assert pipe_data["status"] is not None
    assert pipe_data["build"]["succeeded"] is True
    assert pipe_data["deploy"]["succeeded"] is True
    assert pipe_data["verify"]["passed"] is True

    pipe_cmds = pipe_data["dry_run_commands"]
    assert any("git status" in cmd for cmd in pipe_cmds)
    assert any("ssh" in cmd and "build-host.example.invalid" in cmd for cmd in pipe_cmds)
    assert any(
        "netlab" in cmd and "dut upgrade" in cmd and "--netns ns-pc" in cmd and "--dry-run" in cmd
        for cmd in pipe_cmds
    )
    assert any(
        "pytest" in cmd and "--profile physical" in cmd and "--dry-run" in cmd
        for cmd in pipe_cmds
    )
    assert not list((run_dir / "evidence").glob("*.json"))

    # 5. Formal stage submissions and approvals for analyze and plan
    sub_analyze = _run_cli_json(
        capsys,
        ["stage", "submit", "analyze", "--note", "Requirements captured", "--json"],
    )
    assert sub_analyze["data"]["status"] == "awaiting_approval"

    app_analyze = _run_cli_json(
        capsys,
        ["stage", "approve", "analyze", "--by", "reviewer", "--note", "Approved", "--json"],
    )
    assert app_analyze["data"]["status"] == "approved"

    sub_plan = _run_cli_json(
        capsys,
        ["stage", "submit", "plan", "--note", "Implementation plan captured", "--json"],
    )
    assert sub_plan["data"]["status"] == "awaiting_approval"

    app_plan = _run_cli_json(
        capsys,
        ["stage", "approve", "plan", "--by", "reviewer", "--note", "Approved", "--json"],
    )
    assert app_plan["data"]["status"] == "approved"

    # 6. Report gate blocks (exit code 3) when develop/test lack persisted execution evidence
    blocked_p = _run_cli_json(capsys, ["report", "generate", "--json"], expected_rc=3)
    assert blocked_p["error"]["kind"] == "gate_blocked"

    # 7. Forced report generation succeeds with explicit audit override and renders reports
    report_p = _run_cli_json(
        capsys,
        [
            "report",
            "generate",
            "--force",
            "--reason",
            "Dry-run pipeline verified offline",
            "--by",
            "qa-lead",
            "--json",
        ],
    )
    assert report_p["command"] == "report generate"
    report_data = report_p["data"]
    assert report_data["schema_version"] == 1
    assert report_data["work_id"] == "WI-DRY-01"
    assert report_data["overall_passed"] is False
    assert len(report_data["overrides"]) == 1
    override = report_data["overrides"][0]
    assert override["reason"] == "Dry-run pipeline verified offline"
    assert override["actor"] == "qa-lead"
    assert override["blocked_stages"] == ["develop", "test"]

    md_path = Path(report_data["markdown_path"])
    json_path = Path(report_data["json_path"])
    assert md_path.is_file()
    assert json_path.is_file()

    md_text = md_path.read_text(encoding="utf-8")
    md_text.encode("ascii")
    assert "Gate Override Warnings" in md_text
    assert "Dry-run pipeline verified offline" in md_text
    assert "| analyze | approved |" in md_text
    assert "| plan | approved |" in md_text

    json_doc = json.loads(json_path.read_text(encoding="utf-8"))
    assert json_doc["schema_version"] == 1
    assert json_doc["work_id"] == "WI-DRY-01"
    assert json_doc["overrides"][0]["reason"] == "Dry-run pipeline verified offline"

    state_doc = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert state_doc["stages"]["analyze"]["status"] == "approved"
    assert state_doc["stages"]["plan"]["status"] == "approved"
    assert state_doc["stages"]["report"]["status"] == "passed"
    assert len(state_doc["overrides"]) == 1


def test_firmware_suite_multi_repo_dry_run_composition(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate 3-repo workspace layout: devflow workspace + netlab + api-validator + firmware-repo
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "netlab" / "tests" / "scenarios").mkdir(parents=True)
    api_service_dir = tmp_path / "api-validator" / "tests" / "api" / "service"
    api_service_dir.mkdir(parents=True)
    (tmp_path / "firmware-repo" / "targets" / "default").mkdir(parents=True)

    monkeypatch.chdir(workspace)

    init_p = _run_cli_json(capsys, ["init", "--preset", "firmware-suite", "--json"])
    assert init_p["data"]["preset"] == "firmware-suite"

    # 1. Netlab DUT probe via --suite netlab --probe --dry-run --json
    probe_p = _run_cli_json(
        capsys,
        ["verify", "--suite", "netlab", "--probe", "--dry-run", "--json"],
    )
    probe_data = probe_p["data"]
    assert probe_data["dry_run"] is True
    assert probe_data["passed"] is True
    assert [r["suite"] for r in probe_data["results"]] == ["netlab"]
    assert any(
        "netlab" in cmd and "dut probe" in cmd and "--netns ns-pc" in cmd and "--dry-run" in cmd
        for cmd in probe_data["dry_run_commands"]
    )

    # 2. External API pytest validator via --suite api --scenario tests/api/service/ --dry-run --json
    api_p = _run_cli_json(
        capsys,
        [
            "verify",
            "--suite",
            "api",
            "--scenario",
            "tests/api/service/",
            "--dry-run",
            "--json",
        ],
    )
    api_data = api_p["data"]
    assert api_data["dry_run"] is True
    assert api_data["passed"] is True
    assert [r["suite"] for r in api_data["results"]] == ["api"]
    api_cmds = api_data["dry_run_commands"]
    assert len(api_cmds) == 1
    api_cmd = api_cmds[0]
    assert str((tmp_path / "api-validator" / ".venv" / "bin" / "pytest").resolve()) in api_cmd
    assert str(api_service_dir.resolve()) in api_cmd
    assert "-m api --profile dut.local" in api_cmd
    assert "--netns ns-pc" in api_cmd
    assert "<evidence_dir>/api_report.html" in api_cmd

    # 3. Run all configured suites together (--all-suites --dry-run --json)
    all_p = _run_cli_json(
        capsys,
        ["verify", "--all-suites", "--dry-run", "--json"],
    )
    all_data = all_p["data"]
    assert all_data["dry_run"] is True
    assert all_data["passed"] is True
    assert [r["suite"] for r in all_data["results"]] == ["netlab", "api"]
    all_cmds = all_data["dry_run_commands"]
    assert len(all_cmds) == 2
    assert "--profile physical" in all_cmds[0] and "--dry-run" in all_cmds[0]
    assert "--netns ns-pc" in all_cmds[1]

    # 4. --host-net override maps cleanly to external pytest host_net_arg (--no-netns)
    host_api_p = _run_cli_json(
        capsys,
        ["verify", "--suite", "api", "--host-net", "--dry-run", "--json"],
    )
    host_cmd = host_api_p["data"]["dry_run_commands"][0]
    assert "--no-netns" in host_cmd
    assert "--netns" not in host_cmd


def test_installed_netlab_dry_run_contract_when_available(tmp_path: Path) -> None:
    netlab_bin = shutil.which("netlab")
    if netlab_bin is None:
        pytest.skip("netlab binary not on PATH")

    work_dir = tmp_path / "nl-work"
    work_dir.mkdir()
    profile_path = tmp_path / "dut-profile.yaml"
    profile_path.write_text(
        "\n".join(
            [
                "dut:",
                "  platform: ssh-generic",
                "  host: 192.168.1.1",
                "  user: tester",
                "",
            ]
        ),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            netlab_bin,
            "--profile",
            str(profile_path),
            "--work-dir",
            str(work_dir),
            "dut",
            "probe",
            "--host-net",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}, stdout={proc.stdout!r}"
    payload = _parse_single_json_stdout(proc.stdout)
    assert payload["ok"] is True
    assert "probe" in payload
    assert "boot_state" in payload

    # Also verify `python3 -m devflow schema --json` works cleanly in subprocess
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    df_proc = subprocess.run(
        [sys.executable, "-m", "devflow", "schema", "--json"],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONPATH": src_dir},
        capture_output=True,
        text=True,
        check=False,
    )
    assert df_proc.returncode == 0
    df_payload = _parse_single_json_stdout(df_proc.stdout)
    assert df_payload["command"] == "schema"
    assert df_payload["data"]["schema_version"] == 1
