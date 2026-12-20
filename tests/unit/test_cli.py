"""Unit tests for the devflow CLI entrypoint, init presets, schema, and exit codes."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from devflow.adapters import create_default_registry
from devflow.cli.main import main
from devflow.config.loader import load_devflow_config
from devflow.domain.stages import STAGE_ORDER
from devflow.infra.runner import FakeCommandRunner
from devflow.ports.runner import CommandResult

_ANSI_ESC = "\x1b"


class _TtyStringIO(io.StringIO):
    """StringIO double simulating an interactive TTY stream."""

    def isatty(self) -> bool:
        return True


def _parse_single_json_stdout(raw_stdout: str) -> dict[str, Any]:
    assert _ANSI_ESC not in raw_stdout, f"Unexpected ANSI escape in JSON stdout: {raw_stdout!r}"
    stripped = raw_stdout.strip()
    assert stripped, "Expected JSON payload on stdout, got empty output."
    payload = json.loads(stripped)
    assert isinstance(payload, dict)
    assert payload["schema_version"] == 1
    return payload


def _write_basic_project_yaml(
    project_root: Path,
    *,
    deploy_enabled: bool = False,
    deploy_adapter: str = "noop",
    deploy_options: dict[str, Any] | None = None,
    build_adapter: str = "command",
    build_options: dict[str, Any] | None = None,
    verify_section: dict[str, Any] | None = None,
) -> Path:
    import yaml

    data: dict[str, Any] = {
        "schema_version": 1,
        "project": {
            "name": "cli-sample",
            "profile": "default",
            "description": "CLI test project",
        },
        "workflow": {
            "state_dir": ".devflow",
            "require_approval": ["analyze", "plan"],
        },
        "source": {
            "adapter": "git",
            "enabled": True,
            "options": {"repo_path": "."},
        },
        "build": {
            "adapter": build_adapter,
            "enabled": True,
            "options": build_options
            if build_options is not None
            else {
                "cwd": ".",
                "default_profile": "default",
                "clean_cmd_template": "echo clean-{profile}",
                "build_cmd_template": "echo build-{profile} {env_flag} {extra_args}",
                "env_map": {"prod": "--release"},
            },
        },
        "deploy": {
            "adapter": deploy_adapter,
            "enabled": deploy_enabled,
            "options": deploy_options if deploy_options is not None else {},
        },
        "verify": verify_section
        if verify_section is not None
        else {
            "adapter": "command",
            "enabled": True,
            "options": {
                "cwd": ".",
                "cmd_template": "echo verify-{suite} {scenario} {extra_args}",
            },
        },
        "report": {
            "adapter": "standard",
            "enabled": True,
            "options": {"formats": ["markdown", "json"]},
        },
    }
    cfg_path = project_root / "devflow.yaml"
    cfg_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return cfg_path


def test_cli_init_generates_valid_devflow_yaml_for_each_preset(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = create_default_registry()
    presets = ("generic", "python", "firmware-netlab", "firmware-suite")

    for preset in presets:
        proj_dir = tmp_path / preset
        proj_dir.mkdir()
        monkeypatch.chdir(proj_dir)

        rc = main(["init", "--preset", preset, "--json"])
        captured = capsys.readouterr()
        assert rc == 0
        payload = _parse_single_json_stdout(captured.out)
        assert payload["command"] == "init"
        assert payload["ok"] is True
        assert payload["exit_code"] == 0
        assert payload["data"]["preset"] == preset

        cfg_file = proj_dir / "devflow.yaml"
        assert cfg_file.is_file()
        raw_text = cfg_file.read_text(encoding="utf-8")
        raw_text.encode("ascii")

        cfg = load_devflow_config(proj_dir, env={})
        assert cfg.schema_version == 1

        # All configured adapters/suites in the preset must pass strict option validation.
        registry.resolve("source", cfg.source.adapter, cfg.source.options, project_root=proj_dir)
        registry.resolve("build", cfg.build.adapter, cfg.build.options, project_root=proj_dir)
        registry.resolve("deploy", cfg.deploy.adapter, cfg.deploy.options, project_root=proj_dir)
        registry.resolve("report", cfg.report.adapter, cfg.report.options)
        if cfg.verify.suites:
            for _, suite_cfg in cfg.verify.suites.items():
                registry.resolve("verify", suite_cfg.adapter, suite_cfg.options, project_root=proj_dir)
        else:
            registry.resolve("verify", cfg.verify.adapter, cfg.verify.options, project_root=proj_dir)

        if preset == "firmware-suite":
            assert "netlab" in cfg.verify.suites
            assert "api" in cfg.verify.suites
            assert cfg.verify.default_suite == "netlab"
            assert cfg.verify.suites["netlab"].adapter == "netlab"
            assert cfg.verify.suites["api"].adapter == "pytest"

    # Re-running init without --force must fail with ConfigError (exit code 2).
    monkeypatch.chdir(tmp_path / "generic")
    rc_dup = main(["init", "--preset", "python", "--json"])
    dup_cap = capsys.readouterr()
    assert rc_dup == 2
    dup_payload = _parse_single_json_stdout(dup_cap.out)
    assert dup_payload["ok"] is False
    assert dup_payload["exit_code"] == 2
    assert dup_payload["error"]["kind"] == "config"

    # Re-running with --force overwrites cleanly.
    rc_force = main(["init", "--preset", "python", "--force", "--json"])
    force_cap = capsys.readouterr()
    assert rc_force == 0
    force_payload = _parse_single_json_stdout(force_cap.out)
    assert force_payload["data"]["overwritten"] is True
    assert load_devflow_config(tmp_path / "generic", env={}).verify.adapter == "pytest"

    # --dry-run on init does not write devflow.yaml or AGENTS.md.
    dry_dir = tmp_path / "dry-init"
    dry_dir.mkdir()
    rc_dry_init = main(["--project-root", str(dry_dir), "init", "--preset", "generic", "--dry-run", "--json"])
    dry_cap = capsys.readouterr()
    assert rc_dry_init == 0
    dry_payload = _parse_single_json_stdout(dry_cap.out)
    assert dry_payload["data"]["dry_run"] is True
    assert not (dry_dir / "devflow.yaml").exists()
    assert not (dry_dir / "AGENTS.md").exists()


def test_cli_init_scaffolds_agents_md_and_respects_existing_and_no_agents(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Default init creates AGENTS.md with devflow + superpowers pairing rules.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert main(["--project-root", str(fresh), "init", "--preset", "python", "--json"]) == 0
    p_fresh = _parse_single_json_stdout(capsys.readouterr().out)
    assert p_fresh["data"]["agents_md_created"] is True
    assert p_fresh["data"]["agents_md_skipped"] is False
    agents_file = fresh / "AGENTS.md"
    assert agents_file.is_file()
    agents_text = agents_file.read_text(encoding="utf-8")
    assert agents_text.isascii()
    assert "superpowers" in agents_text
    assert "brainstorming" in agents_text
    assert "DEVFLOW_ACTOR=agent" in agents_text
    assert "devflow metrics" in agents_text

    # Existing AGENTS.md is preserved on initial devflow.yaml creation without --force.
    existing = tmp_path / "existing"
    existing.mkdir()
    custom_agents = "# Custom Agent Rules\n"
    (existing / "AGENTS.md").write_text(custom_agents, encoding="utf-8")
    assert main(["--project-root", str(existing), "init", "--preset", "generic", "--json"]) == 0
    p_existing = _parse_single_json_stdout(capsys.readouterr().out)
    assert p_existing["data"]["agents_md_created"] is False
    assert p_existing["data"]["agents_md_skipped"] is True
    assert (existing / "AGENTS.md").read_text(encoding="utf-8") == custom_agents

    # --force overwrites existing AGENTS.md as well.
    assert main(["--project-root", str(existing), "init", "--preset", "generic", "--force", "--json"]) == 0
    p_force = _parse_single_json_stdout(capsys.readouterr().out)
    assert p_force["data"]["agents_md_overwritten"] is True
    assert "superpowers" in (existing / "AGENTS.md").read_text(encoding="utf-8")

    # --no-agents skips creating AGENTS.md altogether.
    no_agents = tmp_path / "no-agents"
    no_agents.mkdir()
    assert main(["--project-root", str(no_agents), "init", "--preset", "generic", "--no-agents", "--json"]) == 0
    p_no = _parse_single_json_stdout(capsys.readouterr().out)
    assert p_no["data"]["agents_md_path"] is None
    assert p_no["data"]["agents_md_skipped"] is True
    assert not (no_agents / "AGENTS.md").exists()


def test_cli_schema_emits_valid_json_catalog(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    rc = main(["schema", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""

    payload = _parse_single_json_stdout(captured.out)
    assert payload["command"] == "schema"
    assert payload["ok"] is True
    assert payload["exit_code"] == 0

    data = payload["data"]
    assert data["schema_version"] == 1
    assert data["stages"] == [s.value for s in STAGE_ORDER]

    exit_codes = data["exit_codes"]
    for expected_code in ("0", "1", "2", "3", "4"):
        assert expected_code in exit_codes

    commands = data["commands"]
    for required_cmd in (
        "init",
        "run",
        "stage",
        "status",
        "git",
        "build",
        "deploy",
        "verify",
        "pipeline",
        "report",
        "schema",
    ):
        assert required_cmd in commands
    assert "upgrade" in commands["deploy"].get("aliases", [])


def test_cli_full_5_stage_lifecycle_json_output_purity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_basic_project_yaml(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("echo",), returncode=0, stdout="built\n"),
            CommandResult(argv=("echo",), returncode=0, stdout="verified\n"),
        ]
    )

    steps: list[tuple[list[str], str]] = [
        (["run", "create", "End to end feature", "--id", "WI-CLI-1", "--json"], "run create"),
        (["stage", "submit", "analyze", "--note", "reqs ready", "--json"], "stage submit"),
        (["stage", "approve", "analyze", "--by", "reviewer", "--json"], "stage approve"),
        (["stage", "submit", "plan", "--note", "plan ready", "--json"], "stage submit"),
        (["stage", "approve", "plan", "--by", "reviewer", "--json"], "stage approve"),
        (["build", "--json"], "build"),
        (["verify", "--json"], "verify"),
        (["report", "generate", "--json"], "report generate"),
    ]

    last_payload: dict[str, Any] = {}
    for argv, expected_cmd in steps:
        rc = main(argv, runner=runner)
        captured = capsys.readouterr()
        assert rc == 0, f"Step {argv} failed: out={captured.out!r} err={captured.err!r}"
        payload = _parse_single_json_stdout(captured.out)
        assert payload["command"] == expected_cmd
        assert payload["ok"] is True
        assert payload["exit_code"] == 0
        assert payload["error"] is None
        last_payload = payload

    report_data = last_payload["data"]
    assert report_data["overall_passed"] is True
    assert Path(report_data["markdown_path"]).is_file()
    assert Path(report_data["json_path"]).is_file()
    assert len(runner.calls) == 2


def test_cli_maps_errors_to_semantic_exit_codes_under_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    # 1. ConfigError -> 2 (invalid devflow.yaml during load_devflow_config)
    (tmp_path / "devflow.yaml").write_text("unknown_top_key: 1\n", encoding="utf-8")
    rc_cfg = main(["status", "--json"])
    cap_cfg = capsys.readouterr()
    assert rc_cfg == 2
    p_cfg = _parse_single_json_stdout(cap_cfg.out)
    assert p_cfg["ok"] is False
    assert p_cfg["exit_code"] == 2
    assert p_cfg["error"]["kind"] == "config"

    # Missing explicit --config -> 2
    rc_missing = main(["--config", str(tmp_path / "missing.yaml"), "status", "--json"])
    cap_missing = capsys.readouterr()
    assert rc_missing == 2
    p_missing = _parse_single_json_stdout(cap_missing.out)
    assert p_missing["ok"] is False
    assert p_missing["exit_code"] == 2
    assert p_missing["error"]["kind"] == "config"

    # Invalid CLI syntax under --json -> 2 with JSON payload
    rc_cli = main(["--json", "status", "--nonexistent-flag"])
    cap_cli = capsys.readouterr()
    assert rc_cli == 2
    p_cli = _parse_single_json_stdout(cap_cli.out)
    assert p_cli["ok"] is False
    assert p_cli["exit_code"] == 2

    # 2. GateBlockedError -> 3 (report generate with incomplete stages)
    _write_basic_project_yaml(tmp_path)
    assert main(["run", "create", "Blocked run", "--id", "WI-GATE", "--json"]) == 0
    capsys.readouterr()
    rc_gate = main(["report", "generate", "--json"])
    cap_gate = capsys.readouterr()
    assert rc_gate == 3
    p_gate = _parse_single_json_stdout(cap_gate.out)
    assert p_gate["ok"] is False
    assert p_gate["exit_code"] == 3
    assert p_gate["error"]["kind"] == "gate_blocked"

    # 3. PrivilegeError -> 2 (non-interactive sudo failure via SudoRunner)
    _write_basic_project_yaml(
        tmp_path,
        deploy_enabled=True,
        deploy_adapter="netlab_dut",
        deploy_options={
            "netlab_profile": "physical",
            "default_netns": "ns-pc",
            "use_sudo": "always",
        },
    )
    priv_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=("sudo",),
                returncode=1,
                stderr="sudo: a password is required\n",
            )
        ]
    )
    rc_priv = main(["deploy", "--image", "fw.img", "--json"], runner=priv_runner)
    cap_priv = capsys.readouterr()
    assert rc_priv == 2
    p_priv = _parse_single_json_stdout(cap_priv.out)
    assert p_priv["ok"] is False
    assert p_priv["exit_code"] == 2
    assert p_priv["error"]["kind"] == "privilege"

    # 4. ConnectivityError -> 4 (netlab dut JSON error payload kind=connectivity)
    _write_basic_project_yaml(
        tmp_path,
        deploy_enabled=True,
        deploy_adapter="netlab_dut",
        deploy_options={
            "netlab_profile": "physical",
            "default_netns": "ns-pc",
            "use_sudo": "never",
        },
    )
    conn_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=("netlab",),
                returncode=4,
                stdout=json.dumps(
                    {
                        "schema_version": 1,
                        "ok": False,
                        "error": {"kind": "connectivity", "message": "DUT SSH timeout"},
                    }
                ),
            )
        ]
    )
    rc_conn = main(["deploy", "--image", "fw.img", "--json"], runner=conn_runner)
    cap_conn = capsys.readouterr()
    assert rc_conn == 4
    p_conn = _parse_single_json_stdout(cap_conn.out)
    assert p_conn["ok"] is False
    assert p_conn["exit_code"] == 4
    assert p_conn["error"]["kind"] == "connectivity"
    assert "DUT SSH timeout" in p_conn["error"]["message"]

    # 5. ExecutionError -> 1 (build failure and failing verify suite)
    _write_basic_project_yaml(tmp_path)
    fail_build_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("echo",), returncode=2, stderr="compiler error")]
    )
    rc_exec = main(["build", "--json"], runner=fail_build_runner)
    cap_exec = capsys.readouterr()
    assert rc_exec == 1
    p_exec = _parse_single_json_stdout(cap_exec.out)
    assert p_exec["ok"] is False
    assert p_exec["exit_code"] == 1
    assert p_exec["error"]["kind"] == "execution"

    fail_verify_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("echo",), returncode=1, stderr="assertion failed")]
    )
    rc_ver_fail = main(["verify", "--json"], runner=fail_verify_runner)
    cap_ver_fail = capsys.readouterr()
    assert rc_ver_fail == 1
    p_ver_fail = _parse_single_json_stdout(cap_ver_fail.out)
    assert p_ver_fail["ok"] is False
    assert p_ver_fail["exit_code"] == 1
    assert p_ver_fail["error"]["kind"] == "execution"


def test_cli_upgrade_alias_and_log_file_strip_ansi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_basic_project_yaml(
        tmp_path,
        deploy_enabled=True,
        deploy_adapter="command",
        deploy_options={
            "cwd": ".",
            "cmd_template": "flash-tool --image {image}",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NO_COLOR", raising=False)

    tty_out = _TtyStringIO()
    tty_err = _TtyStringIO()
    monkeypatch.setattr(sys, "stdout", tty_out)
    monkeypatch.setattr(sys, "stderr", tty_err)

    log_file = tmp_path / "logs" / "upgrade.log"
    runner = FakeCommandRunner(
        responses=[CommandResult(argv=("flash-tool",), returncode=0, stdout="flashed\n")]
    )

    rc = main(
        ["-l", str(log_file), "upgrade", "--image", "firmware.img"],
        runner=runner,
    )
    assert rc == 0
    assert len(runner.calls) == 1
    assert runner.calls[0].argv == ("flash-tool", "--image", "firmware.img")

    console_text = tty_out.getvalue()
    assert _ANSI_ESC in console_text
    assert "[PASS]" in console_text

    log_text = log_file.read_text(encoding="utf-8")
    assert _ANSI_ESC not in log_text
    assert "[PASS]" in log_text
    assert "deploy" in log_text


def test_cli_multi_suite_verify_and_pipeline_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_basic_project_yaml(
        tmp_path,
        deploy_enabled=True,
        deploy_adapter="command",
        deploy_options={"cwd": ".", "cmd_template": "echo deploy"},
        verify_section={
            "adapter": "command",
            "enabled": True,
            "default_suite": "unit",
            "suites": {
                "unit": {
                    "adapter": "command",
                    "enabled": True,
                    "options": {"cwd": ".", "cmd_template": "echo run-unit"},
                },
                "api": {
                    "adapter": "command",
                    "enabled": True,
                    "options": {"cwd": ".", "cmd_template": "echo run-api"},
                },
            },
        },
    )
    monkeypatch.chdir(tmp_path)

    # Single explicit --suite api
    runner_one = FakeCommandRunner(
        responses=[CommandResult(argv=("echo",), returncode=0, stdout="api ok\n")]
    )
    rc_one = main(["verify", "--suite", "api", "--json"], runner=runner_one)
    cap_one = capsys.readouterr()
    assert rc_one == 0
    p_one = _parse_single_json_stdout(cap_one.out)
    assert [r["suite"] for r in p_one["data"]["results"]] == ["api"]

    # --all-suites runs unit then api
    runner_all = FakeCommandRunner(
        responses=[
            CommandResult(argv=("echo",), returncode=0, stdout="unit ok\n"),
            CommandResult(argv=("echo",), returncode=0, stdout="api ok\n"),
        ]
    )
    rc_all = main(["verify", "--all-suites", "--json"], runner=runner_all)
    cap_all = capsys.readouterr()
    assert rc_all == 0
    p_all = _parse_single_json_stdout(cap_all.out)
    assert [r["suite"] for r in p_all["data"]["results"]] == ["unit", "api"]

    # Pipeline with --skip-deploy and --all-suites and failing second suite -> exit code 1
    runner_pipe = FakeCommandRunner(
        responses=[
            CommandResult(argv=("git",), returncode=0, stdout="main\n"),
            CommandResult(argv=("git",), returncode=0, stdout="abc123 init\n"),
            CommandResult(argv=("git",), returncode=0, stdout=""),
            CommandResult(argv=("echo",), returncode=0, stdout="built\n"),
            CommandResult(argv=("echo",), returncode=0, stdout="unit ok\n"),
            CommandResult(argv=("echo",), returncode=1, stderr="api fail\n"),
        ]
    )
    rc_pipe = main(
        ["pipeline", "--skip-deploy", "--all-suites", "--json"],
        runner=runner_pipe,
    )
    cap_pipe = capsys.readouterr()
    assert rc_pipe == 1
    p_pipe = _parse_single_json_stdout(cap_pipe.out)
    assert p_pipe["ok"] is False
    assert p_pipe["exit_code"] == 1
    assert p_pipe["data"]["deploy"] is None
    assert p_pipe["data"]["aborted_at"] == "verify"


def test_cli_global_flags_work_before_and_after_subcommands_and_dry_run_has_no_side_effects(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    _write_basic_project_yaml(proj_dir)
    # Deliberately keep cwd outside proj_dir to verify --project-root works both before and after.
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)

    # Global flags BEFORE subcommand
    rc_before = main(
        [
            "--project-root",
            str(proj_dir),
            "--json",
            "--no-color",
            "--dry-run",
            "-v",
            "build",
            "--profile",
            "release",
            "--clean",
            "--env",
            "prod",
            "--extra",
            "-j4",
        ]
    )
    cap_before = capsys.readouterr()
    assert rc_before == 0
    p_before = _parse_single_json_stdout(cap_before.out)
    assert p_before["data"]["dry_run"] is True
    assert p_before["data"]["result"]["target"] == "release"
    assert any("-j4" in cmd for cmd in p_before["data"]["dry_run_commands"])
    assert not (proj_dir / ".devflow").exists()
    # Under --json --verbose, diagnostics go to stderr, leaving stdout pure JSON.
    assert "[step]" in cap_before.err

    # Explicit --config without --project-root resolves state under config's directory, not cwd.
    rc_cfg_flag = main(
        [
            "run",
            "create",
            "Config flag run",
            "--id",
            "WI-CFG",
            "--config",
            str(proj_dir / "devflow.yaml"),
            "--json",
        ]
    )
    cap_cfg_flag = capsys.readouterr()
    assert rc_cfg_flag == 0
    assert (proj_dir / ".devflow" / "runs" / "WI-CFG" / "state.json").is_file()
    assert not (other_dir / ".devflow").exists()

    # Global flags AFTER nested subcommand
    rc_after = main(
        [
            "run",
            "create",
            "After flags run",
            "--id",
            "WI-AFTER",
            "--project-root",
            str(proj_dir),
            "--json",
            "--no-color",
        ]
    )
    cap_after = capsys.readouterr()
    assert rc_after == 0
    p_after = _parse_single_json_stdout(cap_after.out)
    assert p_after["data"]["run_id"] == "WI-AFTER"

    # Global --run and --dry-run AFTER status subcommand (no runner injected -> DryRunRunner)
    rc_status = main(
        [
            "status",
            "--project-root",
            str(proj_dir),
            "--run",
            "WI-AFTER",
            "--dry-run",
            "--json",
        ]
    )
    cap_status = capsys.readouterr()
    assert rc_status == 0
    p_status = _parse_single_json_stdout(cap_status.out)
    assert p_status["data"]["dry_run"] is True
    assert p_status["data"]["run_id"] == "WI-AFTER"
    assert not list((proj_dir / ".devflow" / "runs" / "WI-AFTER" / "evidence").glob("status_*.json"))


def test_cli_stage_start_reject_and_run_management_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_basic_project_yaml(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert main(["run", "create", "First run", "--id", "WI-1", "--json"]) == 0
    capsys.readouterr()
    assert main(["run", "create", "Second run", "--id", "WI-2", "--json"]) == 0
    capsys.readouterr()

    # run list
    assert main(["run", "list", "--json"]) == 0
    list_payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert list_payload["data"]["active_run_id"] == "WI-2"
    assert [r["work_id"] for r in list_payload["data"]["runs"]] == ["WI-1", "WI-2"]

    # run use WI-1
    assert main(["run", "use", "WI-1", "--json"]) == 0
    use_payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert use_payload["data"]["run_id"] == "WI-1"

    # stage start / submit / approve / reject -> marks downstream stale
    assert main(["stage", "start", "analyze", "--json"]) == 0
    start_payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert start_payload["data"]["status"] == "in_progress"

    assert main(["stage", "submit", "analyze", "--json"]) == 0
    capsys.readouterr()
    assert main(["stage", "approve", "analyze", "--by", "lead", "--json"]) == 0
    capsys.readouterr()
    assert main(["stage", "submit", "plan", "--json"]) == 0
    capsys.readouterr()
    assert main(["stage", "approve", "plan", "--by", "lead", "--json"]) == 0
    capsys.readouterr()

    assert main(["stage", "reject", "analyze", "--reason", "missing edge case", "--json"]) == 0
    rej_payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert rej_payload["data"]["status"] == "in_progress"
    assert "plan" in rej_payload["data"]["stale_stages"]

    # run show
    assert main(["run", "show", "WI-1", "--json"]) == 0
    show_payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert show_payload["data"]["stages"]["analyze"] == "in_progress"
    assert show_payload["data"]["stages"]["plan"] == "stale"


def test_cli_python_module_entrypoint_and_thin_layering(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--help"]) == 0
    assert "devflow" in capsys.readouterr().out

    proc = subprocess.run(
        [sys.executable, "-m", "devflow", "schema", "--json"],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    payload = _parse_single_json_stdout(proc.stdout)
    assert payload["command"] == "schema"

    # Verify thin CLI layering: no direct subprocess/urllib/print usage in src/devflow/cli/*.py.
    cli_dir = Path(__file__).resolve().parents[2] / "src" / "devflow" / "cli"
    for py_file in sorted(cli_dir.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        src.encode("ascii")
        tree = ast.parse(src, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "subprocess", f"Forbidden subprocess import in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("subprocess")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", f"Forbidden print() in {py_file}"


def test_cli_keyboard_interrupt_exits_130_cleanly_in_human_and_json_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_basic_project_yaml(tmp_path, build_options={"cwd": ".", "build_cmd_template": "echo ok"})
    monkeypatch.chdir(tmp_path)

    class _InterruptRunner:
        def run(self, argv, **_kwargs):
            raise KeyboardInterrupt()

        def format_command(self, argv) -> str:
            return " ".join(argv)

    out_human = io.StringIO()
    err_human = io.StringIO()
    rc_human = main(["build"], runner=_InterruptRunner(), stdout=out_human, stderr=err_human)
    assert rc_human == 130
    assert "Interrupted by user" in out_human.getvalue()
    assert "Traceback" not in err_human.getvalue()

    out_json = io.StringIO()
    err_json = io.StringIO()
    rc_json = main(["build", "--json"], runner=_InterruptRunner(), stdout=out_json, stderr=err_json)
    assert rc_json == 130
    payload = _parse_single_json_stdout(out_json.getvalue())
    assert payload["ok"] is False
    assert payload["exit_code"] == 130
    assert payload["error"]["kind"] == "interrupted"


def test_cli_git_command_remote_local_guard_dry_run_and_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    cfg_path = _write_basic_project_yaml(tmp_path)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["source"]["options"] = {
        "repo_path": ".",
        "prefer_remote": True,
        "remote_host": "builder.example.invalid",
        "remote_port": 2222,
        "remote_user": "ci",
        "remote_repo_path": "/workspace/fw",
    }
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    # 1. Remote git execution via SSH when prefer_remote=true.
    runner_ok = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout=" M src/main.c\n"),
            CommandResult(argv=(), returncode=0, stdout="local-out\n"),
            CommandResult(argv=(), returncode=0, stdout="checked out\n"),
        ]
    )
    rc = main(["git", "--json", "--", "status", "-s"], runner=runner_ok)
    payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc == 0
    assert payload["command"] == "git"
    assert payload["ok"] is True
    assert payload["data"]["result"]["remote"] is True
    assert payload["data"]["result"]["target"] == "remote"
    assert payload["data"]["result"]["cwd"] == "/workspace/fw"
    assert payload["data"]["result"]["stdout"] == " M src/main.c\n"
    assert runner_ok.calls[0].argv[0] == "ssh"
    assert "cd /workspace/fw && git status -s" in runner_ok.calls[0].argv[-1]

    # 2. --local overrides prefer_remote=true.
    rc_local = main(["git", "--local", "--json", "--", "status", "-s"], runner=runner_ok)
    payload_local = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_local == 0
    assert payload_local["data"]["result"]["remote"] is False
    assert payload_local["data"]["result"]["target"] == "local"
    assert runner_ok.calls[1].argv == ("git", "status", "-s")

    # 3. Destructive git command is blocked with exit code 2 unless --allow-destructive is set.
    rc_blocked = main(["git", "--json", "--", "checkout", "--", "README.md"], runner=runner_ok)
    payload_blocked = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_blocked == 2
    assert payload_blocked["ok"] is False
    assert payload_blocked["error"]["kind"] == "config"
    assert "allow-destructive" in payload_blocked["error"]["message"]
    assert len(runner_ok.calls) == 2

    rc_forced = main(
        ["git", "--allow-destructive", "--json", "--", "checkout", "--", "README.md"],
        runner=runner_ok,
    )
    payload_forced = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_forced == 0
    assert payload_forced["ok"] is True
    assert "git checkout -- README.md" in runner_ok.calls[2].argv[-1]

    # 4. --dry-run records command without running git.
    runner_dry_inner = FakeCommandRunner()
    rc_dry = main(
        ["git", "--dry-run", "--json", "--", "commit", "-m", "hello world"],
        runner=runner_dry_inner,
    )
    payload_dry = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_dry == 0
    assert payload_dry["data"]["dry_run"] is True
    assert len(payload_dry["data"]["dry_run_commands"]) == 1
    import shlex

    assert "git commit -m 'hello world'" in shlex.split(payload_dry["data"]["dry_run_commands"][0])[-1]
    assert runner_dry_inner.calls == []

    # 5. Non-zero git exit maps to exit code 1; SSH 255 maps to exit code 4; missing args -> 2.
    runner_err = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=128, stderr="fatal: not a git repository\n"),
            CommandResult(argv=(), returncode=255, stderr="ssh: connect timed out\n"),
        ]
    )
    rc_git_fail = main(["git", "--json", "--", "rev-parse", "HEAD"], runner=runner_err)
    payload_git_fail = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_git_fail == 1
    assert payload_git_fail["ok"] is False
    assert payload_git_fail["error"]["kind"] == "execution"
    assert payload_git_fail["error"]["returncode"] == 128

    rc_ssh_fail = main(["git", "--json", "--", "status"], runner=runner_err)
    payload_ssh_fail = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_ssh_fail == 4
    assert payload_ssh_fail["ok"] is False
    assert payload_ssh_fail["error"]["kind"] == "connectivity"

    rc_missing = main(["git", "--json", "--"], runner=runner_err)
    payload_missing = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_missing == 2
    assert payload_missing["ok"] is False
    assert payload_missing["error"]["kind"] == "config"


def test_cli_git_named_repo_flag(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / "devflow.yaml").write_text(
        """
schema_version: 1
source:
  adapter: "git"
  options:
    repo_path: "."
    prefer_remote: true
    remote_host: "builder.example.invalid"
    remote_port: 2222
    remote_user: "ci"
    remote_repo_path: "/workspace/fw"
    repos:
      frontend:
        repo_path: "frontend"
        prefer_remote: true
        remote_repo_path: "/workspace/frontend"
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout=" M src/App.vue\n")]
    )
    rc = main(["git", "--repo", "frontend", "--json", "--", "status", "-s"], runner=runner)
    payload = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["data"]["result"]["cwd"] == "/workspace/frontend"
    assert "cd /workspace/frontend && git status -s" in runner.calls[0].argv[-1]

    rc_unknown = main(["git", "--repo", "nope", "--json", "--", "status"], runner=runner)
    payload_unknown = _parse_single_json_stdout(capsys.readouterr().out)
    assert rc_unknown == 2
    assert payload_unknown["ok"] is False
    assert payload_unknown["error"]["kind"] == "config"
