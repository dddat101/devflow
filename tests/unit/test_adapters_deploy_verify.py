"""Unit and cross-repo golden JSON contract tests for deploy & verify adapters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from devflow.adapters import (
    CommandDeployAdapter,
    CommandVerifyAdapter,
    NetlabDutDeployAdapter,
    NetlabVerifyAdapter,
    NoopDeployAdapter,
    PytestVerifyAdapter,
    create_default_registry,
)
from devflow.domain.exceptions import (
    ConfigError,
    ConnectivityError,
    ExecutionError,
    PrivilegeError,
)
from devflow.domain.models import DeployResult, VerifyResult
from devflow.infra.runner import DryRunRunner, FakeCommandRunner
from devflow.ports.adapters import DeployAdapter, VerifyAdapter
from devflow.ports.runner import CommandResult


def _netlab_probe_ok_json(
    *,
    reachable: bool = True,
    hostname: str = "dut-lab",
    os_name: str = "Generic Linux",
    active_bank: str = "bank_a",
    sequence: str = "10",
    tools_missing: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "probe": {
                "reachable": reachable,
                "rtt_ms": 1.25 if reachable else None,
                "hostname": hostname,
                "os_name": os_name,
                "uname": f"Linux {hostname} 6.1",
                "tools_available": ["curl", "ip"],
                "tools_missing": tools_missing or [],
            },
            "boot_state": {
                "active_bank": active_bank,
                "sequence": sequence,
                "raw_output": f"active={active_bank} seq={sequence}",
            },
        },
        indent=2,
    )


def _netlab_status_ok_json(
    *,
    uptime: str = "123.45 67.89",
    active_bank: str = "bank_b",
    sequence: str = "42",
) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "telemetry": {
                "uptime": uptime,
                "meminfo": {"MemFree": "256000 kB"},
                "links": ["eth0 UP"],
            },
            "boot_state": {
                "active_bank": active_bank,
                "sequence": sequence,
                "raw_output": f"active={active_bank} seq={sequence}",
            },
        },
        indent=2,
    )


def _netlab_upgrade_ok_json(
    *,
    image_name: str = "firmware_update.img",
    image_bytes: int = 8192,
    pre_bank: str = "bank_a",
    post_bank: str = "bank_b",
    bank_switched: bool = True,
    rebooted: bool = True,
    reboot_recovery_s: float = 24.5,
) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "upgrade": {
                "image_name": image_name,
                "image_bytes": image_bytes,
                "pre_boot": {
                    "active_bank": pre_bank,
                    "sequence": "10",
                    "raw_output": f"active={pre_bank} seq=10",
                },
                "post_boot": {
                    "active_bank": post_bank,
                    "sequence": "11",
                    "raw_output": f"active={post_bank} seq=11",
                },
                "bank_switched": bank_switched,
                "rebooted": rebooted,
                "reboot_recovery_s": reboot_recovery_s,
            },
        },
        indent=2,
    )


def _netlab_error_json(*, kind: str, message: str) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "ok": False,
            "error": {
                "kind": kind,
                "message": message,
            },
        },
        indent=2,
    )


def _write_scorecard_json(
    path: Path,
    *,
    test_id: str,
    verdict: str,
    summary: str,
    checks: list[dict[str, Any]] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "test_id": test_id,
        "title": f"Scenario {test_id}",
        "verdict": verdict,
        "summary": summary,
        "created_at": "2026-12-04T12:00:00+00:00",
        "checks": checks or [],
        "metrics": {"throughput_mbps": 945.2},
        "artifacts": {},
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_capture_manifest_json(evidence_dir: Path, *, test_id: str, outcome: str) -> Path:
    captures_dir = evidence_dir / "captures"
    captures_dir.mkdir(parents=True, exist_ok=True)
    pcap_path = captures_dir / f"{test_id}_wan.pcap"
    pcap_path.write_bytes(b"PCAP")
    manifest_path = captures_dir / "manifest.json"
    payload = {
        "schema_version": 1,
        "generated_at": "2026-12-04T12:00:01+00:00",
        "entries": [
            {
                "test_id": test_id,
                "started_at": "2026-12-04T11:59:50+00:00",
                "stopped_at": "2026-12-04T12:00:00+00:00",
                "outcome": outcome,
                "files": {
                    "wan": {
                        "path": str(pcap_path),
                        "netns": "ns-wan",
                        "interface": "veth-wan",
                        "bpf": "",
                        "snaplen": 96,
                        "size_bytes": 4,
                    }
                },
            }
        ],
    }
    manifest_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest_path


def test_deploy_netlab_dut_parses_success_json_and_passes_allow_same_bank_and_sudo(
    tmp_path: Path,
) -> None:
    fw_file = tmp_path / "dist" / "firmware_update.img"
    fw_file.parent.mkdir(parents=True, exist_ok=True)
    fw_file.write_bytes(b"FW_IMG")

    explicit_netlab_bin = "/opt/netlab-venv/bin/netlab"
    fake_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=0,
                stdout=_netlab_upgrade_ok_json(
                    image_name="firmware_update.img",
                    image_bytes=8192,
                    pre_bank="bank_a",
                    post_bank="bank_a",
                    bank_switched=False,
                    rebooted=True,
                    reboot_recovery_s=19.2,
                ),
            )
        ]
    )
    options = {
        "netlab_bin": explicit_netlab_bin,
        "netlab_profile": "physical",
        "netlab_work_dir": "../netlab-work",
        "default_netns": "ns-pc",
        "http_port": 8088,
        "reboot_timeout_s": 180,
        "allow_same_bank": True,
        "use_sudo": "auto",
    }

    adapter = NetlabDutDeployAdapter(
        options,
        runner=fake_runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    )
    assert isinstance(adapter, DeployAdapter)

    res = adapter.deploy(tmp_path, options, target="dist/firmware_update.img")
    assert isinstance(res, DeployResult)
    assert res.succeeded is True
    assert res.target == "firmware_update.img"
    assert "ns-pc" in res.host
    assert res.deployed_paths == (str(fw_file),)
    assert "8192" in res.summary
    assert "bank_switched=False" in res.summary

    sent_argv = fake_runner.calls[0].argv
    assert sent_argv[:3] == ("sudo", "-n", explicit_netlab_bin)
    assert "--profile" in sent_argv
    assert sent_argv[sent_argv.index("--profile") + 1] == "physical"
    assert "--work-dir" in sent_argv
    assert sent_argv[sent_argv.index("--work-dir") + 1] == str((tmp_path / "../netlab-work").resolve())
    assert "dut" in sent_argv and "upgrade" in sent_argv
    assert str(fw_file) in sent_argv
    assert "--netns" in sent_argv and sent_argv[sent_argv.index("--netns") + 1] == "ns-pc"
    assert "--port" in sent_argv and sent_argv[sent_argv.index("--port") + 1] == "8088"
    assert "--timeout" in sent_argv and sent_argv[sent_argv.index("--timeout") + 1] == "180.0"
    assert "--allow-same-bank" in sent_argv
    assert "--json" in sent_argv

    # --host-net bypasses sudo under use_sudo="auto" even when non-root
    host_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_ok_json())]
    )
    host_adapter = NetlabDutDeployAdapter(
        options,
        runner=host_runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    )
    host_adapter.deploy(
        tmp_path,
        options,
        image="dist/firmware_update.img",
        host_net=True,
        reboot=False,
        allow_same_bank=False,
    )
    host_argv = host_runner.calls[0].argv
    assert host_argv[0] == explicit_netlab_bin
    assert "--host-net" in host_argv
    assert "--netns" not in host_argv
    assert "--no-reboot" in host_argv
    assert "--allow-same-bank" not in host_argv

    # euid == 0 skips sudo under use_sudo="auto"; use_sudo="always" forces sudo -n even at euid == 0
    root_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_ok_json()),
            CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_ok_json()),
        ]
    )
    NetlabDutDeployAdapter(
        options,
        runner=root_runner,
        project_root=tmp_path,
        euid_fn=lambda: 0,
    ).deploy(tmp_path, options, image="dist/firmware_update.img")
    assert root_runner.calls[0].argv[0] == explicit_netlab_bin

    NetlabDutDeployAdapter(
        {**options, "use_sudo": "always"},
        runner=root_runner,
        project_root=tmp_path,
        euid_fn=lambda: 0,
    ).deploy(tmp_path, None, image="dist/firmware_update.img")
    assert root_runner.calls[1].argv[:3] == ("sudo", "-n", explicit_netlab_bin)

    # Non-interactive sudo password prompt raises PrivilegeError cleanly
    sudo_pw_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=1,
                stderr="sudo: a password is required",
            )
        ]
    )
    with pytest.raises(PrivilegeError, match="NOPASSWD"):
        NetlabDutDeployAdapter(
            options,
            runner=sudo_pw_runner,
            project_root=tmp_path,
            euid_fn=lambda: 1000,
        ).deploy(tmp_path, options, image="dist/firmware_update.img")


def test_deploy_netlab_dut_maps_json_error_kinds_to_typed_exceptions(tmp_path: Path) -> None:
    fw_file = tmp_path / "fw.bin"
    fw_file.write_bytes(b"FW")
    options = {
        "netlab_profile": "physical",
        "default_netns": "",
        "use_sudo": "never",
    }

    cases: list[tuple[str, int, type[Exception], str]] = [
        ("connectivity", 4, ConnectivityError, "SSH timeout reaching DUT"),
        ("privilege", 2, PrivilegeError, "Root required for netns"),
        ("config", 2, ConfigError, "Invalid firmware path"),
        ("execution", 1, ExecutionError, "Active bank did not switch"),
    ]
    for kind, rc, exc_cls, msg in cases:
        runner = FakeCommandRunner(
            responses=[
                CommandResult(
                    argv=(),
                    returncode=rc,
                    stdout=_netlab_error_json(kind=kind, message=msg),
                )
            ]
        )
        adapter = NetlabDutDeployAdapter(options, runner=runner, project_root=tmp_path)
        with pytest.raises(exc_cls, match=msg):
            adapter.deploy(tmp_path, options, target=str(fw_file))

    # Unsupported schema_version or non-JSON error falls back to ExecutionError
    bad_schema_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=0,
                stdout=json.dumps({"schema_version": 99, "ok": True, "upgrade": {}}),
            )
        ]
    )
    with pytest.raises(ExecutionError, match="schema_version"):
        NetlabDutDeployAdapter(options, runner=bad_schema_runner, project_root=tmp_path).deploy(
            tmp_path, options, target=str(fw_file)
        )


def test_verify_netlab_probe_and_stats_consume_dut_json_contract(tmp_path: Path) -> None:
    explicit_netlab_bin = "/opt/netlab/.venv/bin/netlab"
    options = {
        "netlab_bin": explicit_netlab_bin,
        "netlab_profile": "physical",
        "netlab_work_dir": "../netlab",
        "default_netns": "ns-pc",
        "use_sudo": "auto",
    }

    # 1. --probe success with sudo -n under --netns ns-pc
    probe_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=0,
                stdout=_netlab_probe_ok_json(
                    reachable=True,
                    hostname="gw-dut",
                    os_name="Linux 6.6",
                    active_bank="bank_b",
                    sequence="21",
                ),
            )
        ]
    )
    adapter = NetlabVerifyAdapter(
        options,
        runner=probe_runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    )
    assert isinstance(adapter, VerifyAdapter)

    probe_res = adapter.verify(tmp_path, options, probe=True)
    assert isinstance(probe_res, VerifyResult)
    assert probe_res.passed is True
    assert probe_res.total == 1
    assert probe_res.failed == 0
    assert "gw-dut" in probe_res.summary
    assert "bank_b" in probe_res.summary
    probe_argv = probe_runner.calls[0].argv
    assert probe_argv[:3] == ("sudo", "-n", explicit_netlab_bin)
    assert probe_argv[-4:] == ("dut", "probe", "--netns", "ns-pc") or (
        "dut" in probe_argv and "probe" in probe_argv and "--json" in probe_argv
    )
    assert "--netns" in probe_argv and probe_argv[probe_argv.index("--netns") + 1] == "ns-pc"
    assert probe_argv[-1] == "--json"

    # 2. --probe unreachable reports passed=False
    unreach_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=0,
                stdout=_netlab_probe_ok_json(reachable=False, hostname="gw-dut"),
            )
        ]
    )
    unreach_res = NetlabVerifyAdapter(
        options,
        runner=unreach_runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    ).verify(tmp_path, options, probe=True, host_net=True)
    assert unreach_res.passed is False
    assert unreach_res.failed == 1
    assert unreach_runner.calls[0].argv[0] == explicit_netlab_bin
    assert "--host-net" in unreach_runner.calls[0].argv

    # 3. --stats consumes `netlab dut status --json`
    stats_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=0,
                stdout=_netlab_status_ok_json(
                    uptime="450.10 120.00",
                    active_bank="bank_a",
                    sequence="77",
                ),
            )
        ]
    )
    stats_res = NetlabVerifyAdapter(
        options,
        runner=stats_runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    ).verify(tmp_path, options, stats=True)
    assert stats_res.passed is True
    assert stats_res.total == 1
    assert "450.10 120.00" in stats_res.summary
    assert "bank_a" in stats_res.summary
    assert "dut" in stats_runner.calls[0].argv and "status" in stats_runner.calls[0].argv

    # 4. JSON connectivity error propagates as ConnectivityError
    err_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=4,
                stdout=_netlab_error_json(kind="connectivity", message="DUT unreachable"),
            )
        ]
    )
    with pytest.raises(ConnectivityError, match="DUT unreachable"):
        NetlabVerifyAdapter(
            options,
            runner=err_runner,
            project_root=tmp_path,
            euid_fn=lambda: 1000,
        ).verify(tmp_path, options, probe=True)


def test_verify_netlab_scenario_resolves_target_passes_artifact_dir_and_ingests_scorecard(
    tmp_path: Path,
) -> None:
    scenario_root = tmp_path / "netlab_repo" / "tests" / "scenarios"
    scenario_root.mkdir(parents=True)
    exact_file = tmp_path / "custom_dir" / "test_custom.py"
    exact_file.parent.mkdir(parents=True)
    exact_file.write_text("def test_x(): pass\n", encoding="utf-8")

    direct_in_root = scenario_root / "suite_dir"
    direct_in_root.mkdir()
    prefixed_file = scenario_root / "test_wire_rate.py"
    prefixed_file.write_text("def test_wr(): pass\n", encoding="utf-8")

    explicit_pytest_bin = "/opt/netlab/.venv/bin/pytest"
    work_dir = tmp_path / "netlab_work"
    options = {
        "pytest_bin": explicit_pytest_bin,
        "netlab_profile": "physical",
        "netlab_work_dir": str(work_dir),
        "scenario_root": "netlab_repo/tests/scenarios",
        "use_sudo": "auto",
        "default_pytest_args": ["-v", "--strict-warnings"],
    }

    evidence_subdir = tmp_path / "run_1" / "evidence" / "netlab_20261204T120000Z"

    def _run_and_emit_artifacts(argv: tuple[str, ...]) -> CommandResult:
        _write_scorecard_json(
            evidence_subdir / "tc_wr_01" / "scorecard.json",
            test_id="TC-WR-01",
            verdict="PASS",
            summary="Wire-rate 945 Mbps passed",
        )
        _write_capture_manifest_json(evidence_subdir, test_id="TC-WR-01", outcome="passed")
        return CommandResult(argv=argv, returncode=0, stdout="1 passed\n")

    runner = FakeCommandRunner(handler=_run_and_emit_artifacts)
    adapter = NetlabVerifyAdapter(
        options,
        runner=runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    )

    # Check all 4 scenario resolution modes:
    # 1) exact existing path
    res1 = adapter.verify(
        tmp_path,
        options,
        suite="netlab",
        scenario=str(exact_file),
        evidence_dir=evidence_subdir,
    )
    argv1 = runner.calls[0].argv
    assert argv1[:3] == ("sudo", "-n", explicit_pytest_bin)
    assert argv1[3] == str(exact_file)
    assert "--profile" in argv1 and argv1[argv1.index("--profile") + 1] == "physical"
    assert "--work-dir" in argv1 and argv1[argv1.index("--work-dir") + 1] == str(work_dir)
    assert "--artifact-dir" in argv1 and argv1[argv1.index("--artifact-dir") + 1] == str(evidence_subdir)
    assert "-v" in argv1 and "--strict-warnings" in argv1
    assert res1.passed is True
    assert res1.total == 1
    assert res1.failed == 0
    assert "TC-WR-01" in res1.summary
    assert "manifest.json" in res1.summary
    assert res1.report_path == str(evidence_subdir)

    # 2) <scenario_root>/<name>
    adapter.verify(tmp_path, options, scenario="suite_dir", evidence_dir=evidence_subdir)
    assert runner.calls[1].argv[3] == str(direct_in_root.resolve())

    # 3) <scenario_root>/test_<name>.py
    adapter.verify(tmp_path, options, scenario="wire_rate", evidence_dir=evidence_subdir)
    assert runner.calls[2].argv[3] == str(prefixed_file.resolve())

    # 4) <scenario_root> with -k <name>
    adapter.verify(tmp_path, options, scenario="tc_wr_02", evidence_dir=evidence_subdir)
    argv4 = runner.calls[3].argv
    assert argv4[3] == str(scenario_root.resolve())
    assert "-k" in argv4 and argv4[argv4.index("-k") + 1] == "tc_wr_02"

    # Failing Scorecard (FAIL verdict) sets passed=False and populates failures
    fail_evidence = tmp_path / "run_1" / "evidence" / "netlab_fail"

    def _fail_handler(argv: tuple[str, ...]) -> CommandResult:
        _write_scorecard_json(
            fail_evidence / "scorecard.json",
            test_id="TC-WR-02",
            verdict="FAIL",
            summary="Throughput below threshold",
            checks=[
                {
                    "name": "throughput",
                    "passed": False,
                    "expected": ">= 900",
                    "actual": "420.0",
                    "severity": "error",
                    "detail": "drop",
                }
            ],
        )
        _write_capture_manifest_json(fail_evidence, test_id="TC-WR-02", outcome="failed")
        return CommandResult(argv=argv, returncode=1, stdout="1 failed\n")

    fail_runner = FakeCommandRunner(handler=_fail_handler)
    fail_res = NetlabVerifyAdapter(
        options,
        runner=fail_runner,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    ).verify(tmp_path, options, scenario="wire_rate", evidence_dir=fail_evidence)
    assert fail_res.passed is False
    assert fail_res.total == 1
    assert fail_res.failed == 1
    assert any("TC-WR-02" in item and "Throughput below threshold" in item for item in fail_res.failures)


def test_verify_pytest_supports_external_repo_cwd_netns_junit_xml_and_artifact_placeholders(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "fw-project"
    project_root.mkdir()
    api_repo = tmp_path / "api-validator"
    (api_repo / "tests" / "api").mkdir(parents=True)
    auth_test = api_repo / "tests" / "api" / "test_auth.py"
    auth_test.write_text("def test_login(): pass\n", encoding="utf-8")

    explicit_pytest_bin = str(api_repo / ".venv" / "bin" / "pytest")
    evidence_dir = project_root / ".devflow" / "runs" / "r1" / "evidence" / "api"

    junit_xml_content = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="1" skipped="1" tests="5" time="2.34">
    <testcase classname="tests.api.test_auth" name="test_ok" time="0.20" />
    <testcase classname="tests.api.test_auth" name="test_token" time="0.50">
      <failure message="AssertionError: expected 200 got 401">detail</failure>
    </testcase>
    <testcase classname="tests.api.test_auth" name="test_setup" time="0.10">
      <error message="ConnectionError: refused">trace</error>
    </testcase>
    <testcase classname="tests.api.test_auth" name="test_ipv6" time="0.00">
      <skipped type="pytest.skip" message="not enabled" />
    </testcase>
  </testsuite>
</testsuites>
"""

    def _api_handler(argv: tuple[str, ...]) -> CommandResult:
        for arg in argv:
            if arg.startswith("--junitxml="):
                xml_path = Path(arg.split("=", 1)[1])
                xml_path.parent.mkdir(parents=True, exist_ok=True)
                xml_path.write_text(junit_xml_content, encoding="utf-8")
        return CommandResult(argv=argv, returncode=1, stdout="1 failed, 2 passed, 1 skipped, 1 error\n")

    api_runner = FakeCommandRunner(handler=_api_handler)
    api_options = {
        "pytest_bin": "../api-validator/.venv/bin/pytest",
        "cwd": "../api-validator",
        "test_root": "tests/api",
        "default_args": ["-m", "api", "--profile", "dut.local"],
        "netns_arg": "--netns",
        "host_net_arg": "--no-netns",
        "default_netns": "ns-pc",
        "use_sudo": "auto",
        "junit_xml": True,
        "artifact_args": ["--html", "{evidence_dir}/api_report.html", "--self-contained-html"],
    }

    adapter = PytestVerifyAdapter(
        api_options,
        runner=api_runner,
        project_root=project_root,
        euid_fn=lambda: 1000,
    )
    assert isinstance(adapter, VerifyAdapter)

    res = adapter.verify(
        project_root,
        api_options,
        suite="api",
        scenario="auth",
        evidence_dir=evidence_dir,
    )
    assert res.suite == "api"
    assert res.passed is False
    assert res.total == 5
    assert res.failed == 2
    assert res.skipped == 1
    assert res.report_path == str(evidence_dir / "junit.xml")
    assert len(res.failures) == 2
    assert any("test_token" in f and "401" in f for f in res.failures)
    assert any("test_setup" in f and "refused" in f for f in res.failures)

    call = api_runner.calls[0]
    assert call.cwd == api_repo.resolve()
    assert call.argv[:3] == ("sudo", "-n", str(Path(explicit_pytest_bin).resolve()))
    assert call.argv[3] == str(auth_test.resolve())
    assert "-m" in call.argv and "api" in call.argv
    assert "--netns" in call.argv and call.argv[call.argv.index("--netns") + 1] == "ns-pc"
    assert f"--junitxml={evidence_dir / 'junit.xml'}" in call.argv
    assert f"{evidence_dir}/api_report.html" in call.argv

    # --host-net forwards host_net_arg (--no-netns) without sudo
    host_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="2 passed in 0.1s\n")]
    )
    host_adapter = PytestVerifyAdapter(
        {**api_options, "junit_xml": False, "artifact_args": []},
        runner=host_runner,
        project_root=project_root,
        euid_fn=lambda: 1000,
    )
    host_res = host_adapter.verify(project_root, None, suite="api", host_net=True)
    assert host_res.passed is True
    assert host_runner.calls[0].argv[0] == str(Path(explicit_pytest_bin).resolve())
    assert "--no-netns" in host_runner.calls[0].argv

    # Plain single-repo pytest without netlab/netns
    plain_repo = tmp_path / "plain-py"
    (plain_repo / "tests").mkdir(parents=True)
    plain_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="4 passed in 0.05s\n")]
    )
    plain_adapter = PytestVerifyAdapter(
        {"pytest_bin": "pytest", "cwd": ".", "test_root": "tests"},
        runner=plain_runner,
        project_root=plain_repo,
        euid_fn=lambda: 1000,
    )
    plain_res = plain_adapter.verify(plain_repo, {})
    assert plain_res.passed is True
    assert plain_res.total == 4
    assert plain_runner.calls[0].argv[0] == "pytest"
    assert plain_runner.calls[0].cwd == plain_repo.resolve()


def test_deploy_noop_and_command_adapters(tmp_path: Path) -> None:
    noop_runner = FakeCommandRunner()
    noop = NoopDeployAdapter({}, runner=noop_runner, project_root=tmp_path)
    assert isinstance(noop, DeployAdapter)
    noop_res = noop.deploy(tmp_path, {}, target="local", dry_run=False)
    assert noop_res.succeeded is True
    assert noop_runner.calls == []

    cmd_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="deployed ok\n")]
    )
    (tmp_path / "scripts").mkdir()
    cmd = CommandDeployAdapter(
        {
            "cwd": "scripts",
            "cmd_template": "./flash.sh --image {image} {extra_args}",
            "extra_args": ["--verify"],
        },
        runner=cmd_runner,
        project_root=tmp_path,
    )
    assert isinstance(cmd, DeployAdapter)
    cmd_res = cmd.deploy(tmp_path, None, target="dist/app.bin", extra_args=["--fast"])
    assert cmd_res.succeeded is True
    assert cmd_res.deployed_paths == ("dist/app.bin",)
    assert cmd_runner.calls[0].cwd == (tmp_path / "scripts").resolve()
    assert cmd_runner.calls[0].argv == ("./flash.sh", "--image", "dist/app.bin", "--verify", "--fast")


def test_verify_command_adapter_supports_default_probe_stats_and_failures(tmp_path: Path) -> None:
    (tmp_path / "qa").mkdir()
    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="all tests green\n"),
            CommandResult(argv=(), returncode=0, stdout="probe ok\n"),
            CommandResult(argv=(), returncode=0, stdout="stats ok\n"),
            CommandResult(argv=(), returncode=1, stdout="", stderr="check failed"),
        ]
    )
    adapter = CommandVerifyAdapter(
        {
            "cwd": "qa",
            "cmd_template": "run_tests.sh --suite {suite} {extra_args}",
            "probe_cmd": "check_target.sh --ping",
            "stats_cmd": "collect_stats.sh --json",
        },
        runner=runner,
        project_root=tmp_path,
    )
    assert isinstance(adapter, VerifyAdapter)

    res_default = adapter.verify(tmp_path, None, suite="smoke", extra_args=["--verbose"])
    assert res_default.passed is True
    assert runner.calls[0].argv == ("run_tests.sh", "--suite", "smoke", "--verbose")
    assert runner.calls[0].cwd == (tmp_path / "qa").resolve()

    res_probe = adapter.verify(tmp_path, None, probe=True)
    assert res_probe.passed is True
    assert runner.calls[1].argv == ("check_target.sh", "--ping")

    res_stats = adapter.verify(tmp_path, None, stats=True)
    assert res_stats.passed is True
    assert runner.calls[2].argv == ("collect_stats.sh", "--json")

    res_fail = adapter.verify(tmp_path, None, suite="smoke")
    assert res_fail.passed is False
    assert res_fail.failed == 1
    assert any("check failed" in item for item in res_fail.failures)


def test_deploy_and_verify_adapters_support_dry_run_runner(tmp_path: Path) -> None:
    fw_file = tmp_path / "fw.bin"
    fw_file.write_bytes(b"FW")
    (tmp_path / "tests" / "scenarios").mkdir(parents=True)

    dry_deploy = DryRunRunner()
    dut_deploy = NetlabDutDeployAdapter(
        {"netlab_profile": "physical", "default_netns": "ns-pc", "use_sudo": "auto"},
        runner=dry_deploy,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    )
    dep_res = dut_deploy.deploy(tmp_path, None, target=str(fw_file), dry_run=True)
    assert dep_res.succeeded is True
    assert "--dry-run" in dry_deploy.recorded_commands[0]
    assert dry_deploy.recorded_commands[0][0] == "netlab"

    dry_verify = DryRunRunner()
    nl_verify = NetlabVerifyAdapter(
        {
            "netlab_profile": "physical",
            "default_netns": "ns-pc",
            "scenario_root": "tests/scenarios",
            "use_sudo": "auto",
        },
        runner=dry_verify,
        project_root=tmp_path,
        euid_fn=lambda: 1000,
    )
    probe_dry = nl_verify.verify(tmp_path, None, probe=True, dry_run=True)
    stats_dry = nl_verify.verify(tmp_path, None, stats=True, dry_run=True)
    scen_dry = nl_verify.verify(
        tmp_path,
        None,
        scenario="wire_rate",
        evidence_dir=tmp_path / "dry_evidence",
        dry_run=True,
    )
    assert probe_dry.passed is True and stats_dry.passed is True and scen_dry.passed is True
    assert "--dry-run" in dry_verify.recorded_commands[0]
    assert "--dry-run" in dry_verify.recorded_commands[1]
    assert "--dry-run" in dry_verify.recorded_commands[2]
    assert dry_verify.recorded_commands[2][0] == "pytest"
    assert not (tmp_path / "dry_evidence").exists()

    dry_pytest = DryRunRunner()
    py_verify = PytestVerifyAdapter(
        {"cwd": ".", "test_root": "tests", "junit_xml": True},
        runner=dry_pytest,
        project_root=tmp_path,
    )
    py_dry_res = py_verify.verify(
        tmp_path,
        None,
        evidence_dir=tmp_path / "py_dry_ev",
        dry_run=True,
    )
    assert py_dry_res.passed is True
    assert not any(arg.startswith("--junitxml=") for arg in dry_pytest.recorded_commands[0])
    assert not (tmp_path / "py_dry_ev").exists()


def test_deploy_and_verify_registry_and_strict_option_validation(tmp_path: Path) -> None:
    registry = create_default_registry()
    fake_runner = FakeCommandRunner()

    assert isinstance(
        registry.resolve("deploy", "noop", {}, runner=fake_runner, project_root=tmp_path),
        NoopDeployAdapter,
    )
    assert isinstance(
        registry.resolve(
            "deploy",
            "command",
            {"cmd_template": "echo {image}"},
            runner=fake_runner,
            project_root=tmp_path,
        ),
        CommandDeployAdapter,
    )
    assert isinstance(
        registry.resolve("deploy", "netlab_dut", {}, runner=fake_runner, project_root=tmp_path),
        NetlabDutDeployAdapter,
    )
    assert isinstance(
        registry.resolve(
            "verify",
            "command",
            {"cmd_template": "pytest"},
            runner=fake_runner,
            project_root=tmp_path,
        ),
        CommandVerifyAdapter,
    )
    assert isinstance(
        registry.resolve("verify", "pytest", {}, runner=fake_runner, project_root=tmp_path),
        PytestVerifyAdapter,
    )
    assert isinstance(
        registry.resolve("verify", "netlab", {}, runner=fake_runner, project_root=tmp_path),
        NetlabVerifyAdapter,
    )

    # Strict unknown-key rejections across all 6 adapters
    with pytest.raises(ConfigError, match="extra_key"):
        NoopDeployAdapter.validate_options({"extra_key": 1})
    with pytest.raises(ConfigError, match="bad_cmd_deploy"):
        CommandDeployAdapter.validate_options({"cmd_template": "echo ok", "bad_cmd_deploy": 1})
    with pytest.raises(ConfigError, match="bad_dut_opt"):
        NetlabDutDeployAdapter.validate_options({"bad_dut_opt": True})
    with pytest.raises(ConfigError, match="bad_cmd_verify"):
        CommandVerifyAdapter.validate_options({"cmd_template": "pytest", "bad_cmd_verify": 1})
    with pytest.raises(ConfigError, match="bad_pytest_opt"):
        PytestVerifyAdapter.validate_options({"bad_pytest_opt": "x"})
    with pytest.raises(ConfigError, match="bad_nl_verify"):
        NetlabVerifyAdapter.validate_options({"bad_nl_verify": "x"})

    # Invalid option types/values rejected
    with pytest.raises(ConfigError):
        NetlabDutDeployAdapter.validate_options({"use_sudo": "sometimes"})
    with pytest.raises(ConfigError):
        NetlabDutDeployAdapter.validate_options({"http_port": 70000})
    with pytest.raises(ConfigError):
        NetlabDutDeployAdapter.validate_options({"reboot_timeout_s": -5})
    with pytest.raises(ConfigError):
        NetlabDutDeployAdapter.validate_options({"allow_same_bank": "yes"})
    with pytest.raises(ConfigError):
        PytestVerifyAdapter.validate_options({"default_args": "-m api"})
    with pytest.raises(ConfigError):
        PytestVerifyAdapter.validate_options({"junit_xml": "true"})
    with pytest.raises(ConfigError):
        NetlabVerifyAdapter.validate_options({"use_sudo": "maybe"})
    with pytest.raises(ConfigError):
        NetlabVerifyAdapter.validate_options({"default_pytest_args": "-v"})


def test_edge_cases_mutual_exclusion_junit_testsuite_root_and_manifest_schema(
    tmp_path: Path,
) -> None:
    # 1. Mutual exclusion and missing evidence_dir for {evidence_dir} placeholder
    nl_adapter = NetlabVerifyAdapter({}, runner=FakeCommandRunner(), project_root=tmp_path)
    with pytest.raises(ConfigError):
        nl_adapter.verify(tmp_path, {}, probe=True, stats=True)
    with pytest.raises(ConfigError):
        nl_adapter.verify(tmp_path, {}, probe=True, scenario="wire_rate")

    dut_adapter = NetlabDutDeployAdapter({}, runner=FakeCommandRunner(), project_root=tmp_path)
    with pytest.raises(ConfigError):
        dut_adapter.deploy(tmp_path, {}, target="fw.bin", netns="ns-pc", host_net=True)

    py_missing_ev = PytestVerifyAdapter(
        {"artifact_args": ["--html", "{evidence_dir}/r.html"]},
        runner=FakeCommandRunner(),
        project_root=tmp_path,
    )
    with pytest.raises(ConfigError, match="evidence_dir"):
        py_missing_ev.verify(tmp_path, None, evidence_dir=None)

    # 2. Direct <testsuite> root element in JUnit XML + cwd-relative pytest_bin
    ext_repo = tmp_path / "ext"
    (ext_repo / ".venv" / "bin").mkdir(parents=True)
    (ext_repo / ".venv" / "bin" / "pytest").write_text("#!/bin/sh\n", encoding="utf-8")
    (ext_repo / "tests").mkdir(parents=True)
    ev_dir = tmp_path / "ev"

    def _single_suite_handler(argv: tuple[str, ...]) -> CommandResult:
        for arg in argv:
            if arg.startswith("--junitxml="):
                xml_path = Path(arg.split("=", 1)[1])
                xml_path.parent.mkdir(parents=True, exist_ok=True)
                xml_path.write_text(
                    '<?xml version="1.0"?>'
                    '<testsuite name="pytest" tests="2" failures="0" errors="0" skipped="1" time="0.4">'
                    '<testcase classname="t" name="test_a" time="0.2"/>'
                    '<testcase classname="t" name="test_b" time="0.0"><skipped/></testcase>'
                    "</testsuite>",
                    encoding="utf-8",
                )
        return CommandResult(argv=argv, returncode=0, stdout="")

    ext_runner = FakeCommandRunner(handler=_single_suite_handler)
    ext_adapter = PytestVerifyAdapter(
        {"cwd": "ext", "pytest_bin": ".venv/bin/pytest", "test_root": "tests"},
        runner=ext_runner,
        project_root=tmp_path,
    )
    ext_res = ext_adapter.verify(tmp_path, None, evidence_dir=ev_dir)
    assert ext_res.passed is True
    assert ext_res.total == 2
    assert ext_res.skipped == 1
    assert ext_runner.calls[0].argv[0] == str((ext_repo / ".venv" / "bin" / "pytest").resolve())

    # 3. Unsupported capture manifest schema_version raises ExecutionError
    bad_ev = tmp_path / "bad_ev"
    (bad_ev / "captures").mkdir(parents=True)
    (bad_ev / "captures" / "manifest.json").write_text(
        json.dumps({"schema_version": 2, "entries": []}),
        encoding="utf-8",
    )
    bad_manifest_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="1 passed\n")]
    )
    with pytest.raises(ExecutionError, match="schema_version"):
        NetlabVerifyAdapter({}, runner=bad_manifest_runner, project_root=tmp_path).verify(
            tmp_path, {}, evidence_dir=bad_ev
        )


def test_netlab_adapters_omit_netns_and_host_net_when_unset_and_honor_explicit_host_net(
    tmp_path: Path,
) -> None:
    from devflow.adapters.deploy_netlab_dut import resolve_netns_selection

    assert resolve_netns_selection("") == ("", False)
    assert resolve_netns_selection("   ") == ("", False)
    assert resolve_netns_selection("", host_net=True) == ("", True)
    assert resolve_netns_selection("", netns="") == ("", True)
    assert resolve_netns_selection("ns-pc", netns="") == ("", True)
    assert resolve_netns_selection("ns-pc") == ("ns-pc", False)

    fw_file = tmp_path / "fw.bin"
    fw_file.write_bytes(b"FW")
    unset_opts = {"netlab_profile": "physical", "default_netns": "", "use_sudo": "never"}

    deploy_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_ok_json()),
            CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_ok_json()),
            CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_ok_json()),
        ]
    )
    deploy_adapter = NetlabDutDeployAdapter(
        unset_opts, runner=deploy_runner, project_root=tmp_path
    )
    deploy_adapter.deploy(tmp_path, unset_opts, target=str(fw_file))
    unset_deploy_argv = deploy_runner.calls[0].argv
    assert "--netns" not in unset_deploy_argv
    assert "--host-net" not in unset_deploy_argv

    deploy_adapter.deploy(tmp_path, unset_opts, target=str(fw_file), host_net=True)
    assert "--host-net" in deploy_runner.calls[1].argv
    assert "--netns" not in deploy_runner.calls[1].argv

    deploy_adapter.deploy(tmp_path, unset_opts, target=str(fw_file), netns="ns-override")
    ovr_argv = deploy_runner.calls[2].argv
    assert "--netns" in ovr_argv and ovr_argv[ovr_argv.index("--netns") + 1] == "ns-override"
    assert "--host-net" not in ovr_argv

    verify_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout=_netlab_probe_ok_json()),
            CommandResult(argv=(), returncode=0, stdout=_netlab_status_ok_json()),
            CommandResult(argv=(), returncode=0, stdout=_netlab_probe_ok_json()),
        ]
    )
    verify_adapter = NetlabVerifyAdapter(
        unset_opts, runner=verify_runner, project_root=tmp_path
    )
    verify_adapter.verify(tmp_path, unset_opts, probe=True)
    assert "--netns" not in verify_runner.calls[0].argv
    assert "--host-net" not in verify_runner.calls[0].argv

    verify_adapter.verify(tmp_path, unset_opts, stats=True)
    assert "--netns" not in verify_runner.calls[1].argv
    assert "--host-net" not in verify_runner.calls[1].argv

    verify_adapter.verify(tmp_path, unset_opts, probe=True, host_net=True)
    assert "--host-net" in verify_runner.calls[2].argv
    assert "--netns" not in verify_runner.calls[2].argv


def test_discover_netlab_artifacts_tolerates_malformed_auxiliary_json_and_validates_scorecard(
    tmp_path: Path,
) -> None:
    from devflow.adapters import discover_netlab_artifacts

    ev_dir = tmp_path / "evidence"
    tc_dir = ev_dir / "tc_wr_01"
    tc_dir.mkdir(parents=True)

    # 0-byte and truncated auxiliary JSON outputs plus non-dict JSON must be tolerated.
    (tc_dir / "python_forward.json").write_text("", encoding="utf-8")
    (tc_dir / "iperf3_reverse.json").write_text('{"intervals": [', encoding="utf-8")
    (tc_dir / "raw_array.json").write_text("[1, 2, 3]\n", encoding="utf-8")

    sc_path = _write_scorecard_json(
        tc_dir / "scorecard.json",
        test_id="TC-WR-01",
        verdict="PASS",
        summary="Wire rate ok",
    )
    _write_capture_manifest_json(ev_dir, test_id="TC-WR-01", outcome="passed")

    artifacts = discover_netlab_artifacts(ev_dir)
    assert len(artifacts.scorecards) == 1
    assert artifacts.scorecards[0][0] == sc_path
    assert artifacts.scorecards[0][1]["test_id"] == "TC-WR-01"
    assert artifacts.manifest_path == ev_dir / "captures" / "manifest.json"

    # Malformed scorecard JSON itself must still fail strictly.
    bad_sc_dir = tmp_path / "bad_sc_ev"
    bad_sc_dir.mkdir(parents=True)
    (bad_sc_dir / "scorecard.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ExecutionError, match="Scorecard"):
        discover_netlab_artifacts(bad_sc_dir)


def test_command_verify_adapter_remote_ssh_execution_and_probe(tmp_path: Path) -> None:
    opts = {
        "cwd": str(tmp_path / "frontend"),
        "remote_host": "builder.example.invalid",
        "remote_port": 2222,
        "remote_user": "ci",
        "remote_cwd": "/workspace/frontend",
        "extra_path": "/usr/local/bin",
        "cmd_template": "sh -c 'yarn typecheck && yarn lint && yarn build:base'",
        "probe_cmd": "sh -c 'node -v && yarn -v'",
    }
    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="v24.4.1\n4.17.0\n"),
            CommandResult(argv=(), returncode=0, stdout="built in 12s\n"),
            CommandResult(argv=(), returncode=255, stderr="ssh: connect failed\n"),
        ]
    )
    adapter = CommandVerifyAdapter(opts, runner=runner, project_root=tmp_path)

    probe_res = adapter.verify(tmp_path, opts, suite="frontend", probe=True)
    assert probe_res.passed is True
    assert runner.calls[0].argv[0] == "ssh"
    assert "-p" in runner.calls[0].argv and "2222" in runner.calls[0].argv
    assert "cd /workspace/frontend &&" in runner.calls[0].argv[-1]
    assert "export PATH=/usr/local/bin:$PATH" in runner.calls[0].argv[-1]
    assert "yarn -v" in runner.calls[0].argv[-1]

    build_res = adapter.verify(tmp_path, opts, suite="frontend")
    assert build_res.passed is True
    assert "yarn build:base" in runner.calls[1].argv[-1]

    with pytest.raises(ConnectivityError, match="connect failed"):
        adapter.verify(tmp_path, opts, suite="frontend")

    dry_res = adapter.verify(tmp_path, opts, suite="frontend", dry_run=True)
    assert dry_res.passed is True
    assert len(runner.calls) == 3
