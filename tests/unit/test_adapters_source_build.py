"""Unit tests for adapter registry, git source adapter, and local/remote build adapters."""

from __future__ import annotations

import importlib.metadata
import shlex
from pathlib import Path
from types import MappingProxyType

import pytest

from devflow.adapters import (
    AdapterRegistry,
    CommandBuildAdapter,
    GitSourceAdapter,
    RemoteSshBuildAdapter,
    TriageReport,
    create_default_registry,
    find_destructive_git_reason,
    parse_triage_output,
)
from devflow.adapters.build_command import render_command_template
from devflow.domain.exceptions import ConfigError, ConnectivityError, ExecutionError
from devflow.domain.models import (
    BuildResult,
    EnvOptionValue,
    GitCommandResult,
    SourceStatus,
    TriageFinding,
)
from devflow.infra.runner import DryRunRunner, FakeCommandRunner
from devflow.ports.adapters import BuildAdapter, SourceAdapter
from devflow.ports.runner import CommandResult


def test_adapter_registry_resolves_builtin_and_rejects_unknown_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    registry = create_default_registry()
    assert isinstance(registry, AdapterRegistry)

    fake_runner = FakeCommandRunner()
    git_adapter = registry.resolve(
        "Source",
        "GIT",
        {"repo_path": "repo"},
        runner=fake_runner,
        project_root=tmp_path,
    )
    assert isinstance(git_adapter, GitSourceAdapter)
    assert isinstance(git_adapter, SourceAdapter)

    cmd_adapter = registry.resolve(
        "build",
        "command",
        {"build_cmd_template": "make {profile}"},
        runner=fake_runner,
        project_root=tmp_path,
    )
    assert isinstance(cmd_adapter, CommandBuildAdapter)
    assert isinstance(cmd_adapter, BuildAdapter)

    ssh_adapter = registry.resolve(
        "build",
        "remote_ssh",
        {
            "host": "builder.example.invalid",
            "user": "ci",
            "remote_source_dir": "/workspace/src",
            "build_cmd_template": "make {profile}",
        },
        runner=fake_runner,
        project_root=tmp_path,
    )
    assert isinstance(ssh_adapter, RemoteSshBuildAdapter)
    assert isinstance(ssh_adapter, BuildAdapter)

    # Custom registration and entry-point discovery
    class CustomBuildPlugin:
        name = "custom_ep"

        def __init__(self, options: MappingProxyType[str, object]) -> None:
            self.options = dict(options)

    registry.register("build", "custom_local", lambda options, **deps: CustomBuildPlugin(options))
    local_custom = registry.resolve("build", "custom_local", {"flag": True})
    assert local_custom.options == {"flag": True}

    class _FakeEntryPoint:
        name = "ep_plugin"
        group = "devflow.build"

        @staticmethod
        def load() -> type[CustomBuildPlugin]:
            return CustomBuildPlugin

    def _fake_entry_points(*, group: str = "") -> list[_FakeEntryPoint]:
        if group == "devflow.build":
            return [_FakeEntryPoint()]
        return []

    monkeypatch.setattr(importlib.metadata, "entry_points", _fake_entry_points)
    discovered = registry.resolve("build", "ep_plugin", {"x": 42})
    assert isinstance(discovered, CustomBuildPlugin)
    assert discovered.options == {"x": 42}

    with pytest.raises(ConfigError) as exc_info:
        registry.resolve("build", "nonexistent_adapter", {})
    err_msg = str(exc_info.value)
    assert "nonexistent_adapter" in err_msg
    assert "command" in err_msg
    assert "remote_ssh" in err_msg


def test_adapter_strict_options_validation_rejects_unknown_keys() -> None:
    git_adapter = GitSourceAdapter()
    cmd_adapter = CommandBuildAdapter()
    ssh_adapter = RemoteSshBuildAdapter()

    # Unknown option keys rejected for all three adapters
    with pytest.raises(ConfigError, match="bogus_git_opt"):
        git_adapter.validate_options({"repo_path": ".", "bogus_git_opt": 1})

    with pytest.raises(ConfigError, match="bogus_cmd_opt"):
        cmd_adapter.validate_options({"cwd": ".", "bogus_cmd_opt": True})

    with pytest.raises(ConfigError, match="bogus_ssh_opt"):
        ssh_adapter.validate_options(
            {
                "host": "builder.example.invalid",
                "user": "ci",
                "remote_source_dir": "/src",
                "bogus_ssh_opt": "bad",
            }
        )

    # Invalid option types / constraints also rejected
    with pytest.raises(ConfigError):
        git_adapter.validate_options({"remote_log_glob": "logs/*.log; rm -rf /"})
    with pytest.raises(ConfigError):
        git_adapter.validate_options({"remote_port": "22"})
    with pytest.raises(ConfigError):
        git_adapter.validate_options({"remote_port": True})
    with pytest.raises(ConfigError):
        git_adapter.validate_options({"remote_port": 70000})

    with pytest.raises(ConfigError):
        cmd_adapter.validate_options({"env_map": ["not", "a", "mapping"]})
    with pytest.raises(ConfigError):
        cmd_adapter.validate_options({"triage_patterns": "error:"})
    with pytest.raises(ConfigError):
        cmd_adapter.validate_options({"triage_patterns": ["[unclosed("]})

    with pytest.raises(ConfigError):
        ssh_adapter.validate_options({"host": "builder.example.invalid", "user": "ci"})
    with pytest.raises(ConfigError):
        ssh_adapter.validate_options(
            {
                "host": "builder.example.invalid",
                "user": "ci",
                "remote_source_dir": "/src",
                "fetch_mode": "ftp",
            }
        )
    with pytest.raises(ConfigError):
        ssh_adapter.validate_options(
            {
                "host": "builder.example.invalid",
                "user": "ci",
                "remote_source_dir": "/src",
                "port": "2222",
            }
        )


def test_git_source_adapter_reads_local_and_optional_remote_status(tmp_path: Path) -> None:
    local_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("git",), returncode=0, stdout="feat/workflow\n"),
            CommandResult(argv=("git",), returncode=0, stdout="a1b2c3d Add retry handler\n"),
            CommandResult(argv=("git",), returncode=0, stdout=" M src/app.py\n?? ignored_no\n"),
        ]
    )
    adapter = GitSourceAdapter(runner=local_runner)
    assert isinstance(adapter, SourceAdapter)

    local_opts = MappingProxyType({"repo_path": "../firmware-repo"})
    details = adapter.inspect_details(tmp_path, local_opts)
    status = details.status

    assert isinstance(status, SourceStatus)
    assert status.branch == "feat/workflow"
    assert details.branch == "feat/workflow"
    assert details.last_commit == "a1b2c3d Add retry handler"
    assert details.dirty_count == 2
    assert status.dirty is True
    assert status.head_sha == "a1b2c3d"
    assert details.remote_online is None
    assert details.remote_dirty_count is None
    assert details.latest_remote_log == ""

    expected_repo_dir = (tmp_path / "../firmware-repo").resolve()
    assert status.path == str(expected_repo_dir)
    assert local_runner.calls[0].argv == ("git", "rev-parse", "--abbrev-ref", "HEAD")
    assert local_runner.calls[0].cwd == expected_repo_dir
    assert local_runner.calls[1].argv == ("git", "log", "-1", "--oneline")
    assert local_runner.calls[2].argv == ("git", "status", "-s", "-uno")

    # Local + remote inspection
    remote_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("git",), returncode=0, stdout="main\n"),
            CommandResult(argv=("git",), returncode=0, stdout="deadbeef Clean baseline\n"),
            CommandResult(argv=("git",), returncode=0, stdout=""),
            CommandResult(argv=("ssh",), returncode=0, stdout="OK\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout=" M config.mk\n"),
            CommandResult(
                argv=("ssh",),
                returncode=0,
                stdout="-rw-r--r-- 1 ci ci 2048 Dec  4 10:00 build_logs/build_20261204.log\n",
            ),
        ]
    )
    remote_adapter = GitSourceAdapter(runner=remote_runner)
    remote_opts = {
        "repo_path": ".",
        "remote_host": "builder.example.invalid",
        "remote_port": 2222,
        "remote_user": "ci",
        "remote_key_path": "/home/ci/.ssh/id_ed25519",
        "remote_repo_path": "/workspace/fw",
        "remote_log_glob": "build_logs/build_*.log",
    }
    remote_details = remote_adapter.inspect_details(tmp_path, remote_opts)
    remote_status = remote_details.status

    assert remote_details.branch == "main"
    assert remote_details.last_commit == "deadbeef Clean baseline"
    assert remote_details.dirty_count == 0
    assert remote_status.dirty is False
    assert remote_details.remote_online is True
    assert remote_details.remote_dirty_count == 1
    assert remote_details.latest_remote_log == "build_logs/build_20261204.log"
    assert "remote_online=True" in remote_status.summary
    assert "build_logs/build_20261204.log" in remote_status.summary

    ssh_probe_call = remote_runner.calls[3].argv
    assert ssh_probe_call[0] == "ssh"
    assert "-p" in ssh_probe_call and "2222" in ssh_probe_call
    assert "ci@builder.example.invalid" in ssh_probe_call
    assert "echo OK" in ssh_probe_call[-1]

    ssh_log_call = remote_runner.calls[5].argv
    assert "ls -lt build_logs/build_*.log | head -n 1" in ssh_log_call[-1]

    findings = remote_adapter.collect_triage(tmp_path, remote_opts)
    assert any(
        isinstance(item, TriageFinding) and item.severity == "warning"
        for item in findings
    )

    # Remote offline (SSH exit 255) sets remote_online=False without crashing status
    offline_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("git",), returncode=0, stdout="main\n"),
            CommandResult(argv=("git",), returncode=0, stdout="deadbeef Clean baseline\n"),
            CommandResult(argv=("git",), returncode=0, stdout=""),
            CommandResult(argv=("ssh",), returncode=255, stderr="Connection timed out"),
        ]
    )
    offline_details = GitSourceAdapter(runner=offline_runner).inspect_details(tmp_path, remote_opts)
    assert offline_details.remote_online is False
    assert offline_details.remote_dirty_count is None
    assert offline_details.latest_remote_log == ""


def test_remote_ssh_build_adapter_runs_clean_build_verifies_local_mount_and_parses_triage(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "targets" / "board-a" / "firmware_update.img"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b"FIRMWARE_IMAGE_BYTES")

    triage_payload = CommandResult(
        argv=("ssh",),
        returncode=1,
        stdout=(
            "src/main.c:42:10: error: implicit declaration of function 'init_hw'\n"
            "include/net.h:15: warning: unused parameter 'ctx'\n"
            "error: image checksum section missing\n"
            "all done\n"
        ),
        stderr="WARNING: deprecated profile flag\n",
    )
    fake_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("ssh",), returncode=0, stdout="cleaned\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout="built ok\n"),
            triage_payload,
            triage_payload,
        ]
    )

    options = {
        "host": "builder.example.invalid",
        "port": 2222,
        "user": "ci",
        "key_path": "/tmp/ci_key",
        "remote_source_dir": "/opt/fw-src",
        "env_bootstrap": "source ~/.fw_build_env.sh",
        "extra_path": "/opt/toolchain/bin",
        "default_profile": "default",
        "clean_cmd_template": "fw_clean {profile}",
        "build_cmd_template": "fw_build --cwd {profile} {env_flag} {extra_args}",
        "env_map": {"dev": "BUILD_ENV=dev", "prod": "BUILD_ENV=prod"},
        "triage_cmd": "fw_triage --cwd",
        "local_artifact_template": "targets/{profile}/firmware_update.img",
        "fetch_mode": "local_mount",
    }

    adapter = RemoteSshBuildAdapter(options, runner=fake_runner, project_root=tmp_path)
    assert isinstance(adapter, BuildAdapter)

    build_res = adapter.build(
        profile="board-a",
        clean=True,
        env_name="dev",
        extra_args=["-j4", "TAG={env_flag}"],
    )
    assert isinstance(build_res, BuildResult)
    assert build_res.succeeded is True
    assert build_res.target == "board-a"
    assert build_res.artifacts == (str(artifact),)

    assert len(fake_runner.calls) == 2
    clean_ssh_cmd = fake_runner.calls[0].argv[-1]
    assert "cd /opt/fw-src && " in clean_ssh_cmd
    assert "export PATH=/opt/toolchain/bin:$PATH" in clean_ssh_cmd
    assert "source ~/.fw_build_env.sh" in clean_ssh_cmd
    assert "fw_clean board-a" in clean_ssh_cmd

    build_ssh_cmd = fake_runner.calls[1].argv[-1]
    assert "cd /opt/fw-src && " in build_ssh_cmd
    parsed_build_tokens = shlex.split(build_ssh_cmd)
    remote_script = parsed_build_tokens[-1]
    assert "fw_build --cwd board-a BUILD_ENV=dev -j4 'TAG={env_flag}'" in remote_script
    assert remote_script.count("BUILD_ENV=dev") == 1

    triage_res = adapter.triage_report()
    assert isinstance(triage_res, TriageReport)
    assert "all done" in triage_res.raw_output
    assert "WARNING: deprecated profile flag" in triage_res.raw_output
    assert len(triage_res.findings) == 4

    triage_findings = adapter.triage()
    assert isinstance(triage_findings, tuple)
    assert triage_findings == triage_res.findings

    f0, f1, f2, f3 = triage_res.findings
    assert f0.severity == "error"
    assert f0.path == "src/main.c"
    assert f0.line == 42
    assert "implicit declaration" in f0.title
    assert f1.severity == "warning"
    assert f1.path == "include/net.h"
    assert f1.line == 15
    assert f2.severity == "error"
    assert f3.severity == "warning"

    # Missing local_mount artifact raises ExecutionError
    artifact.unlink()
    missing_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("ssh",), returncode=0, stdout="built\n")]
    )
    missing_adapter = RemoteSshBuildAdapter(options, runner=missing_runner, project_root=tmp_path)
    with pytest.raises(ExecutionError, match="artifact"):
        missing_adapter.build(profile="board-a")


def test_remote_ssh_build_adapter_scp_fetch_mode(tmp_path: Path) -> None:
    local_dir = tmp_path / "dist"
    local_dir.mkdir(parents=True, exist_ok=True)
    fetched = local_dir / "firmware_update.img"

    def _fake_handler(argv: tuple[str, ...]) -> CommandResult:
        if argv[0] == "scp":
            fetched.write_bytes(b"SCP_PAYLOAD")
        return CommandResult(argv=argv, returncode=0, stdout="ok\n")

    fake_runner = FakeCommandRunner(handler=_fake_handler)
    options = {
        "host": "builder.example.invalid",
        "port": 2200,
        "user": "ci",
        "key_path": "/tmp/id_scp",
        "remote_source_dir": "/opt/fw-src",
        "build_cmd_template": "fw_build {profile}",
        "fetch_mode": "scp",
        "remote_artifact_template": "/opt/fw-src/out/{profile}/firmware_update.img",
        "local_artifact_dir": "dist",
    }
    adapter = RemoteSshBuildAdapter(options, runner=fake_runner, project_root=tmp_path)
    result = adapter.build(profile="gateway-v1")

    assert result.succeeded is True
    assert result.artifacts == (str(fetched),)
    assert len(fake_runner.calls) == 2
    assert fake_runner.calls[0].argv[0] == "ssh"
    scp_argv = fake_runner.calls[1].argv
    assert scp_argv[0] == "scp"
    assert "-o" in scp_argv and "BatchMode=yes" in scp_argv
    assert "-P" in scp_argv and scp_argv[scp_argv.index("-P") + 1] == "2200"
    assert "-i" in scp_argv and scp_argv[scp_argv.index("-i") + 1] == "/tmp/id_scp"
    assert "ci@builder.example.invalid:/opt/fw-src/out/gateway-v1/firmware_update.img" in scp_argv
    assert str(fetched) in scp_argv

    # Fallback to local_artifact_template renders {profile} when local_artifact_dir is omitted
    fallback_dest = tmp_path / "artifacts" / "gateway-v2" / "custom.img"

    def _fallback_handler(argv: tuple[str, ...]) -> CommandResult:
        if argv[0] == "scp":
            fallback_dest.parent.mkdir(parents=True, exist_ok=True)
            fallback_dest.write_bytes(b"FALLBACK_SCP")
        return CommandResult(argv=argv, returncode=0, stdout="ok\n")

    fallback_runner = FakeCommandRunner(handler=_fallback_handler)
    fallback_adapter = RemoteSshBuildAdapter(
        {
            "host": "builder.example.invalid",
            "user": "ci",
            "remote_source_dir": "/opt/fw-src",
            "build_cmd_template": "fw_build {profile}",
            "fetch_mode": "scp",
            "remote_artifact_template": "/opt/fw-src/out/{profile}/firmware_update.img",
            "local_artifact_template": "artifacts/{profile}/custom.img",
        },
        runner=fallback_runner,
        project_root=tmp_path,
    )
    fallback_res = fallback_adapter.build(profile="gateway-v2")
    assert fallback_res.artifacts == (str(fallback_dest),)
    assert str(fallback_dest) in fallback_runner.calls[1].argv


def test_remote_ssh_build_adapter_raises_connectivity_error_on_ssh_255(tmp_path: Path) -> None:
    options = {
        "host": "builder.example.invalid",
        "user": "ci",
        "remote_source_dir": "/opt/fw-src",
        "build_cmd_template": "fw_build {profile}",
        "triage_cmd": "fw_triage",
    }

    build_fail_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=("ssh",),
                returncode=255,
                stderr="ssh: connect to host builder.example.invalid: Connection refused",
            )
        ]
    )
    adapter = RemoteSshBuildAdapter(options, runner=build_fail_runner, project_root=tmp_path)
    with pytest.raises(ConnectivityError, match="Connection refused"):
        adapter.build(profile="default")

    triage_fail_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=("ssh",),
                returncode=255,
                stderr="Permission denied (publickey)",
            )
        ]
    )
    triage_adapter = RemoteSshBuildAdapter(options, runner=triage_fail_runner, project_root=tmp_path)
    with pytest.raises(ConnectivityError, match="Permission denied"):
        triage_adapter.triage()

    scp_255_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("ssh",), returncode=0, stdout="ok\n"),
            CommandResult(argv=("scp",), returncode=255, stderr="ssh: connect failed"),
        ]
    )
    scp_255_adapter = RemoteSshBuildAdapter(
        {
            **options,
            "fetch_mode": "scp",
            "remote_artifact_template": "/opt/fw-src/{profile}/fw.img",
            "local_artifact_dir": "dist",
        },
        runner=scp_255_runner,
        project_root=tmp_path,
    )
    with pytest.raises(ConnectivityError, match="connect failed"):
        scp_255_adapter.build(profile="default")


def test_command_build_adapter_build_and_triage(tmp_path: Path) -> None:
    artifact = tmp_path / "build" / "release" / "app.bin"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b"BIN")

    triage_log = tmp_path / "build" / "compile.log"
    triage_log.write_text(
        "src/core.c:9: error: missing semicolon\n"
        "CUSTOM_ALERT: buffer nearly full\n",
        encoding="utf-8",
    )

    fake_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("make",), returncode=0, stdout="cleaned\n"),
            CommandResult(argv=("make",), returncode=0, stdout="built\n"),
        ]
    )
    options = {
        "cwd": "sub",
        "default_profile": "release",
        "clean_cmd_template": "make clean PROFILE={profile}",
        "build_cmd_template": "make {profile} {env_flag} {extra_args}",
        "env_map": {"prod": "MODE=prod"},
        "artifact_template": "build/{profile}/app.bin",
        "triage_log_path": "build/compile.log",
        "triage_patterns": [r"^CUSTOM_ALERT:\s*(?P<message>.+)$"],
    }
    (tmp_path / "sub").mkdir()

    adapter = CommandBuildAdapter(options, runner=fake_runner, project_root=tmp_path)
    assert isinstance(adapter, BuildAdapter)

    res = adapter.build(clean=True, env_name="prod", extra_args=["-j2", "V=1"])
    assert res.succeeded is True
    assert res.target == "release"
    assert res.artifacts == (str(artifact),)
    assert fake_runner.calls[0].argv == ("make", "clean", "PROFILE=release")
    assert fake_runner.calls[0].cwd == (tmp_path / "sub").resolve()
    assert fake_runner.calls[1].argv == ("make", "release", "MODE=prod", "-j2", "V=1")

    with pytest.raises(ConfigError, match="staging"):
        adapter.build(env_name="staging")

    findings_from_file = adapter.triage()
    assert isinstance(findings_from_file, tuple)
    assert len(findings_from_file) == 2
    assert findings_from_file[0].path == "src/core.c"
    assert findings_from_file[0].line == 9
    assert findings_from_file[0].severity == "error"
    assert findings_from_file[1].severity == "warning" or findings_from_file[1].severity == "info"
    assert "buffer nearly full" in findings_from_file[1].title

    report_from_file = adapter.triage_report()
    assert isinstance(report_from_file, TriageReport)
    assert report_from_file.findings == findings_from_file
    assert "CUSTOM_ALERT: buffer nearly full" in report_from_file.raw_output

    direct_findings = parse_triage_output(
        "\x1b[31merror:\x1b[0m failed step\nwarning: low memory\n",
        source="command",
    )
    assert [f.severity for f in direct_findings] == ["error", "warning"]


def test_source_and_build_adapters_support_dry_run_runner(tmp_path: Path) -> None:
    dry = DryRunRunner()

    git_adapter = GitSourceAdapter(
        {
            "repo_path": ".",
            "remote_host": "builder.example.invalid",
            "remote_user": "ci",
            "remote_repo_path": "/src/fw",
            "remote_log_glob": "logs/*.log",
        },
        runner=dry,
        project_root=tmp_path,
    )
    status = git_adapter.inspect_status()
    assert isinstance(status, SourceStatus)
    assert len(dry.recorded_commands) == 6

    cmd_dry = DryRunRunner()
    cmd_adapter = CommandBuildAdapter(
        {
            "build_cmd_template": "make {profile}",
            "artifact_template": "dist/{profile}/missing.bin",
        },
        runner=cmd_dry,
        project_root=tmp_path,
    )
    cmd_res = cmd_adapter.build(profile="demo", dry_run=True)
    assert cmd_res.succeeded is True
    assert cmd_dry.recorded_commands == [("make", "demo")]

    ssh_dry = DryRunRunner()
    ssh_adapter = RemoteSshBuildAdapter(
        {
            "host": "builder.example.invalid",
            "user": "ci",
            "remote_source_dir": "/opt/src",
            "clean_cmd_template": "make clean {profile}",
            "build_cmd_template": "make {profile}",
            "local_artifact_template": "missing/{profile}/fw.img",
            "fetch_mode": "local_mount",
        },
        runner=ssh_dry,
        project_root=tmp_path,
    )
    ssh_res = ssh_adapter.build(profile="lab", clean=True)
    assert ssh_res.succeeded is True
    assert len(ssh_dry.recorded_commands) == 2
    assert ssh_dry.recorded_commands[0][0] == "ssh"

    scp_dry = DryRunRunner()
    scp_adapter = RemoteSshBuildAdapter(
        {
            "host": "builder.example.invalid",
            "user": "ci",
            "remote_source_dir": "/opt/src",
            "build_cmd_template": "make {profile}",
            "fetch_mode": "scp",
            "remote_artifact_template": "/opt/src/{profile}/fw.img",
            "local_artifact_dir": "dist-not-created",
        },
        runner=scp_dry,
        project_root=tmp_path,
    )
    scp_res = scp_adapter.build(profile="lab")
    assert scp_res.succeeded is True
    assert [c[0] for c in scp_dry.recorded_commands] == ["ssh", "scp"]


def test_template_substitution_is_single_pass_and_protocol_calls_work(tmp_path: Path) -> None:
    rendered = render_command_template(
        "fw_build --cwd {profile} {env_flag} {extra_args}",
        profile="board {env_flag}",
        env_flag="BUILD_ENV=dev",
        extra_args=["--tag={profile}", "a;b"],
    )
    assert rendered == "fw_build --cwd 'board {env_flag}' BUILD_ENV=dev '--tag={profile}' 'a;b'"

    rendered_empty = render_command_template(
        "fw_build --cwd {profile} {env_flag} {extra_args}",
        profile="default",
        env_flag="",
        extra_args=None,
    )
    assert rendered_empty == "fw_build --cwd default"

    with pytest.raises(ConfigError, match="unknown_key"):
        render_command_template("make {unknown_key}", profile="default")

    # Verify BuildAdapter protocol call signature `(project_root, options, *, target=..., dry_run=...)`
    proto_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("make",), returncode=0, stdout="ok\n")]
    )
    artifact = tmp_path / "out" / "proto-p" / "app.bin"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"OK")
    proto_adapter = CommandBuildAdapter(runner=proto_runner)
    proto_res = proto_adapter.build(
        tmp_path,
        {
            "build_cmd_template": "make {profile}",
            "artifact_template": "out/{profile}/app.bin",
        },
        target="proto-p",
        dry_run=False,
    )
    assert proto_res.target == "proto-p"
    assert proto_res.artifacts == (str(artifact),)
    assert proto_runner.calls[0].argv == ("make", "proto-p")


def test_command_and_remote_ssh_build_append_extra_args_when_placeholder_omitted(
    tmp_path: Path,
) -> None:
    # 1. CommandBuildAdapter with generic preset template ("make {profile}")
    generic_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("make",), returncode=0, stdout="ok\n")]
    )
    generic_adapter = CommandBuildAdapter(
        {"build_cmd_template": "make {profile}"},
        runner=generic_runner,
        project_root=tmp_path,
    )
    generic_res = generic_adapter.build(profile="release", extra_args=["-j4", "V=1"])
    assert generic_res.command == ("make", "release", "-j4", "V=1")
    assert generic_runner.calls[0].argv == ("make", "release", "-j4", "V=1")

    # 2. CommandBuildAdapter with python preset template ("python3 -m compileall -q src")
    py_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("python3",), returncode=0, stdout="ok\n")]
    )
    py_adapter = CommandBuildAdapter(
        {"build_cmd_template": "python3 -m compileall -q src"},
        runner=py_runner,
        project_root=tmp_path,
    )
    py_res = py_adapter.build(extra_args='-f -x "ignored dir"')
    assert py_res.command == ("python3", "-m", "compileall", "-q", "src", "-f", "-x", "ignored dir")
    assert py_runner.calls[0].argv == (
        "python3",
        "-m",
        "compileall",
        "-q",
        "src",
        "-f",
        "-x",
        "ignored dir",
    )

    # 3. RemoteSshBuildAdapter when {extra_args} is omitted from build_cmd_template
    ssh_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("ssh",), returncode=0, stdout="ok\n")]
    )
    ssh_adapter = RemoteSshBuildAdapter(
        {
            "host": "builder.example.invalid",
            "user": "ci",
            "remote_source_dir": "/opt/src",
            "build_cmd_template": "make {profile}",
        },
        runner=ssh_runner,
        project_root=tmp_path,
    )
    ssh_adapter.build(profile="board-a", extra_args=["-j8", "TAG=v 1"])
    ssh_cmd = ssh_runner.calls[0].argv[-1]
    parsed = shlex.split(ssh_cmd)
    assert "make board-a -j8 'TAG=v 1'" in parsed[-1]


def test_git_source_adapter_prefer_remote_skips_local_mount_and_validates_options(
    tmp_path: Path,
) -> None:
    adapter = GitSourceAdapter()

    with pytest.raises(ConfigError, match="prefer_remote"):
        adapter.validate_options({"prefer_remote": True})
    with pytest.raises(ConfigError, match="prefer_remote"):
        adapter.validate_options({"prefer_remote": True, "remote_host": "builder.example.invalid"})
    with pytest.raises(ConfigError, match="prefer_remote"):
        adapter.validate_options({"prefer_remote": "yes"})

    env_opts = adapter.validate_options(
        {
            "repo_path": ".",
            "prefer_remote": EnvOptionValue("true"),
            "remote_host": "builder.example.invalid",
            "remote_port": 2222,
            "remote_user": "ci",
            "remote_repo_path": "/workspace/fw",
        }
    )
    assert env_opts.prefer_remote is True

    ssh_only_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("ssh",), returncode=0, stdout="syslog\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout="a199ccf Implement logflash\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout=" M src/main.c\n"),
            CommandResult(
                argv=("ssh",),
                returncode=0,
                stdout="-rw-r--r-- 1 ci ci 1024 Dec  9 10:00 fw_logs/build_1.log\n",
            ),
        ]
    )
    remote_opts = {
        "repo_path": str(tmp_path / "slow-samba-mount"),
        "prefer_remote": True,
        "remote_host": "builder.example.invalid",
        "remote_port": 2222,
        "remote_user": "ci",
        "remote_repo_path": "/workspace/fw",
        "remote_log_glob": "fw_logs/build_*.log",
    }
    remote_adapter = GitSourceAdapter(remote_opts, runner=ssh_only_runner, project_root=tmp_path)
    details = remote_adapter.inspect_details()

    assert details.source_mode == "remote"
    assert details.branch == "syslog"
    assert details.last_commit == "a199ccf Implement logflash"
    assert details.dirty_count == 1
    assert details.remote_online is True
    assert details.remote_dirty_count == 1
    assert details.latest_remote_log == "fw_logs/build_1.log"
    assert details.status.path == "builder.example.invalid:/workspace/fw"
    assert "mode=remote_ssh" in details.status.summary

    # Every single command must go over ssh (never touching the local mount).
    assert len(ssh_only_runner.calls) == 4
    assert all(call.argv[0] == "ssh" for call in ssh_only_runner.calls)
    assert "git rev-parse --abbrev-ref HEAD" in ssh_only_runner.calls[0].argv[-1]
    assert "cd /workspace/fw && " in ssh_only_runner.calls[0].argv[-1]

    # collect_triage emits only remote dirty warning (no duplicate local warning).
    triage_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=("ssh",), returncode=0, stdout="syslog\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout="a199ccf Implement logflash\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout=" M src/main.c\n"),
            CommandResult(argv=("ssh",), returncode=0, stdout=""),
        ]
    )
    findings = GitSourceAdapter(remote_opts, runner=triage_runner, project_root=tmp_path).collect_triage()
    assert len(findings) == 1
    assert "Remote git working tree" in findings[0].title

    # SSH 255 in prefer_remote mode propagates ConnectivityError (exit code 4).
    down_runner = FakeCommandRunner(
        responses=[CommandResult(argv=("ssh",), returncode=255, stderr="Connection refused")]
    )
    with pytest.raises(ConnectivityError, match="Connection refused"):
        GitSourceAdapter(remote_opts, runner=down_runner, project_root=tmp_path).inspect_details()


def test_git_source_adapter_run_git_and_destructive_guard(tmp_path: Path) -> None:
    safe_cases = [
        ["status", "-s"],
        ["log", "-n", "5", "--oneline"],
        ["diff", "HEAD~1"],
        ["add", "src/app.c"],
        ["commit", "-m", "Add remote git support"],
        ["restore", "--staged", "src/app.c"],
        ["clean", "-nd"],
        ["branch", "-d", "merged-branch"],
        ["stash", "list"],
    ]
    for args in safe_cases:
        assert find_destructive_git_reason(args) is None, f"Unexpectedly blocked safe args: {args}"

    destructive_cases = [
        ["reset", "--hard", "HEAD"],
        ["reset", "--merge", "HEAD~1"],
        ["-C", "sub", "reset", "--hard"],
        ["checkout", "--", "src/app.c"],
        ["checkout", "-f", "main"],
        ["restore", "src/app.c"],
        ["restore", "--staged", "--worktree", "src/app.c"],
        ["clean", "-fd"],
        ["push", "--force", "origin", "main"],
        ["push", "-f", "origin", "main"],
        ["push", "--force-with-lease=main", "origin", "main"],
        ["push", "origin", "+main:main"],
        ["commit", "--amend", "--no-edit"],
        ["-c", "core.fileMode=false", "commit", "--amend"],
        ["branch", "-D", "unmerged"],
        ["rebase", "origin/main"],
        ["stash", "drop"],
        ["stash", "clear"],
    ]
    for args in destructive_cases:
        assert find_destructive_git_reason(args) is not None, f"Failed to block destructive args: {args}"

    remote_opts = {
        "repo_path": ".",
        "prefer_remote": True,
        "remote_host": "builder.example.invalid",
        "remote_port": 2222,
        "remote_user": "ci",
        "remote_repo_path": "/workspace/fw",
    }
    fake_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout=" M a.c\n"),
            CommandResult(argv=(), returncode=0, stdout="local status\n"),
            CommandResult(argv=(), returncode=0, stdout="HEAD is now at abc1234\n"),
            CommandResult(argv=(), returncode=128, stderr="fatal: bad revision 'nope'\n"),
            CommandResult(argv=(), returncode=255, stderr="ssh: connect failed\n"),
        ]
    )
    adapter = GitSourceAdapter(remote_opts, runner=fake_runner, project_root=tmp_path)

    # 1. Auto target uses remote SSH when prefer_remote=True.
    res_remote = adapter.run_git(["status", "-s"])
    assert isinstance(res_remote, GitCommandResult)
    assert res_remote.succeeded is True
    assert res_remote.remote is True
    assert res_remote.target == "remote"
    assert res_remote.host == "builder.example.invalid"
    assert res_remote.cwd == "/workspace/fw"
    assert res_remote.stdout == " M a.c\n"
    assert fake_runner.calls[0].argv[0] == "ssh"
    assert "cd /workspace/fw && git status -s" in fake_runner.calls[0].argv[-1]
    assert GitCommandResult.from_dict(res_remote.to_dict()) == res_remote

    # 2. Explicit target="local" runs locally even when prefer_remote=True.
    res_local = adapter.run_git(["status", "-s"], target="local")
    assert res_local.succeeded is True
    assert res_local.remote is False
    assert res_local.target == "local"
    assert res_local.cwd == str(tmp_path.resolve())
    assert fake_runner.calls[1].argv == ("git", "status", "-s")

    # 3. Destructive command blocked unless allow_destructive=True.
    with pytest.raises(ConfigError, match="allow-destructive"):
        adapter.run_git(["reset", "--hard", "HEAD"])
    res_allowed = adapter.run_git(["reset", "--hard", "HEAD"], allow_destructive=True)
    assert res_allowed.succeeded is True
    assert "git reset --hard HEAD" in fake_runner.calls[2].argv[-1]

    # 4. Non-zero git exit returns succeeded=False without crashing.
    res_fail = adapter.run_git(["rev-parse", "--verify", "nope"])
    assert res_fail.succeeded is False
    assert res_fail.returncode == 128
    assert "bad revision" in res_fail.stderr

    # 5. SSH 255 raises ConnectivityError.
    with pytest.raises(ConnectivityError, match="connect failed"):
        adapter.run_git(["status"])

    # 6. Direct dry_run=True never invokes underlying runner.
    calls_before = len(fake_runner.calls)
    res_dry = adapter.run_git(["commit", "-m", "hello world"], dry_run=True)
    assert res_dry.succeeded is True
    assert len(fake_runner.calls) == calls_before


def test_git_source_adapter_named_repos_inherit_ssh_and_route_run_git(tmp_path: Path) -> None:
    opts = {
        "repo_path": str(tmp_path / "fw"),
        "prefer_remote": True,
        "remote_host": "builder.example.invalid",
        "remote_port": 2222,
        "remote_user": "ci",
        "remote_repo_path": "/workspace/fw",
        "repos": {
            "frontend": {
                "repo_path": str(tmp_path / "frontend"),
                "prefer_remote": True,
                "remote_repo_path": "/workspace/frontend",
            }
        },
    }
    fake_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout=" M src/App.vue\n"),
            CommandResult(argv=(), returncode=0, stdout="?? local.txt\n"),
        ]
    )
    adapter = GitSourceAdapter(opts, runner=fake_runner, project_root=tmp_path)

    res_fe = adapter.run_git(["status", "-s"], repo="frontend")
    assert res_fe.succeeded is True
    assert res_fe.remote is True
    assert res_fe.host == "builder.example.invalid"
    assert res_fe.cwd == "/workspace/frontend"
    assert fake_runner.calls[0].argv[0] == "ssh"
    assert "-p" in fake_runner.calls[0].argv
    assert "2222" in fake_runner.calls[0].argv
    assert "cd /workspace/frontend && git status -s" in fake_runner.calls[0].argv[-1]

    res_local = adapter.run_git(["status", "-s"], repo="frontend", target="local")
    assert res_local.remote is False
    assert res_local.cwd == str((tmp_path / "frontend").resolve())

    with pytest.raises(ConfigError, match="Unknown source repository 'unknown'"):
        adapter.run_git(["status"], repo="unknown")
