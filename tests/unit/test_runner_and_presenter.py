"""Unit tests for command runners, log tee, and terminal/JSON presenters."""

from __future__ import annotations

import io
import json
import shlex
import sys
from pathlib import Path

import pytest

from devflow.domain.exceptions import (
    CommandError,
    ConfigError,
    ConnectivityError,
    PrivilegeError,
)
from devflow.infra.logging_utils import strip_ansi, tee_output_to_file
from devflow.infra.runner import (
    DryRunRunner,
    FakeCommandRunner,
    LocalRunner,
    SshRunner,
    SudoRunner,
)
from devflow.ports.presenter import ConsolePresenter
from devflow.ports.runner import CommandResult, CommandRunner
from devflow.presentation import (
    JsonPresenter,
    RichPresenter,
    TerminalPresenter,
    create_presenter,
)

_BOX_DRAWING_CHARS = set(
    "\u250c\u2500\u2510\u2502\u2514\u2518\u251c\u2524\u252c\u2534\u253c\u2554\u2550\u2557\u2551\u255a\u255d"
)


class _TtyStringIO(io.StringIO):
    """StringIO double simulating an interactive TTY stream."""

    def isatty(self) -> bool:
        return True


def test_ssh_runner_quotes_arguments_and_sets_batch_mode() -> None:
    fake = FakeCommandRunner(
        responses=[
            CommandResult(argv=("ssh",), returncode=0, stdout="ok\n", stderr=""),
        ]
    )
    runner = SshRunner(
        "target.example.invalid",
        user="deploy",
        port=2222,
        identity_file=Path("/tmp/test_key"),
        connect_timeout_s=5,
        inner=fake,
    )
    assert isinstance(runner, CommandRunner)

    remote_argv = ["sh", "-c", "echo 'hello world'; ls /var/log/app name"]
    result = runner.run(remote_argv, cwd="/opt/work dir", env={"FOO": "a b"})

    assert result.returncode == 0
    assert result.stdout == "ok\n"
    assert len(fake.calls) == 1

    sent_argv = fake.calls[0].argv
    assert sent_argv[0] == "ssh"
    assert "-o" in sent_argv
    batch_idx = sent_argv.index("-o")
    assert sent_argv[batch_idx + 1] == "BatchMode=yes"
    assert "-p" in sent_argv and sent_argv[sent_argv.index("-p") + 1] == "2222"
    assert "-i" in sent_argv and sent_argv[sent_argv.index("-i") + 1] == "/tmp/test_key"
    assert "ConnectTimeout=5" in sent_argv
    assert "deploy@target.example.invalid" in sent_argv

    remote_cmd = sent_argv[-1]
    assert "cd '/opt/work dir' && " in remote_cmd
    assert "env 'FOO=a b'" in remote_cmd
    assert shlex.quote(remote_argv[2]) in remote_cmd

    formatted = runner.format_command(["uname", "-a"])
    assert "BatchMode=yes" in formatted
    assert "deploy@target.example.invalid" in formatted

    # SSH transport exit code 255 maps to ConnectivityError.
    failing_ssh = SshRunner(
        "target.example.invalid",
        inner=FakeCommandRunner(
            responses=[CommandResult(argv=("ssh",), returncode=255, stderr="Connection refused")]
        ),
    )
    with pytest.raises(ConnectivityError, match="Connection refused"):
        failing_ssh.run(["true"])

    # Non-255 remote exit code maps to CommandError.
    failing_remote = SshRunner(
        "target.example.invalid",
        inner=FakeCommandRunner(
            responses=[CommandResult(argv=("ssh",), returncode=2, stderr="bad arg")]
        ),
    )
    with pytest.raises(CommandError) as exc_info:
        failing_remote.run(["false"])
    assert exc_info.value.returncode == 2


def test_sudo_runner_auto_mode_wraps_non_root_and_raises_privilege_error_on_password_prompt() -> None:
    with pytest.raises(ConfigError):
        SudoRunner(FakeCommandRunner(), mode="sometimes")

    # Non-root in auto mode wraps with `sudo -n`.
    fake_non_root = FakeCommandRunner()
    runner_non_root = SudoRunner(
        fake_non_root,
        mode="auto",
        non_interactive=True,
        euid_fn=lambda: 1000,
    )
    runner_non_root.run(["systemctl", "restart", "demo.service"])
    assert fake_non_root.calls[0].argv == (
        "sudo",
        "-n",
        "systemctl",
        "restart",
        "demo.service",
    )

    # Interactive mode omits `-n`.
    fake_interactive = FakeCommandRunner()
    runner_interactive = SudoRunner(
        fake_interactive,
        mode="auto",
        non_interactive=False,
        euid_fn=lambda: 1000,
    )
    runner_interactive.run(["id"])
    assert fake_interactive.calls[0].argv == ("sudo", "id")

    # Root in auto mode skips sudo.
    fake_root = FakeCommandRunner()
    runner_root = SudoRunner(
        fake_root,
        mode="auto",
        non_interactive=True,
        euid_fn=lambda: 0,
    )
    runner_root.run(["id"])
    assert fake_root.calls[0].argv == ("id",)

    # `always` wraps even when euid == 0; `never` skips even when euid != 0.
    fake_always = FakeCommandRunner()
    SudoRunner(fake_always, mode="always", euid_fn=lambda: 0).run(["id"])
    assert fake_always.calls[0].argv == ("sudo", "-n", "id")

    fake_never = FakeCommandRunner()
    SudoRunner(fake_never, mode="never", euid_fn=lambda: 1000).run(["id"])
    assert fake_never.calls[0].argv == ("id",)

    # Password prompt / sudoers failure raises PrivilegeError with actionable hint.
    for err_msg in (
        "sudo: a password is required",
        "sudo: a terminal is required to read the password",
        "Sorry, user builder is not allowed to execute '/bin/id' as root",
    ):
        pw_runner = SudoRunner(
            FakeCommandRunner(
                responses=[
                    CommandResult(
                        argv=("sudo", "-n", "id"),
                        returncode=1,
                        stderr=err_msg,
                    )
                ]
            ),
            mode="auto",
            non_interactive=True,
            euid_fn=lambda: 1000,
        )
        with pytest.raises(PrivilegeError) as priv_exc:
            pw_runner.run(["id"])
        msg = str(priv_exc.value).lower()
        assert "sudoers" in msg or "nopasswd" in msg

    # Ordinary non-zero exit from the wrapped command still raises CommandError.
    cmd_fail_runner = SudoRunner(
        FakeCommandRunner(
            responses=[
                CommandResult(
                    argv=("sudo", "-n", "ls", "/missing"),
                    returncode=2,
                    stderr="ls: cannot access '/missing': No such file or directory",
                )
            ]
        ),
        mode="auto",
        euid_fn=lambda: 1000,
    )
    with pytest.raises(CommandError) as cmd_exc:
        cmd_fail_runner.run(["ls", "/missing"])
    assert not isinstance(cmd_exc.value, PrivilegeError)

    # DryRunRunner composes cleanly under SudoRunner.
    dry = DryRunRunner()
    dry_sudo = SudoRunner(dry, mode="auto", euid_fn=lambda: 1000)
    dry_res = dry_sudo.run(["ip", "link", "show"])
    assert dry_res.returncode == 0
    assert dry.recorded_commands == [("sudo", "-n", "ip", "link", "show")]


def test_sudo_runner_wrapping_ssh_runner_preserves_connectivity_error() -> None:
    ssh_conn_fail = SshRunner(
        "target.example.invalid",
        inner=FakeCommandRunner(
            responses=[
                CommandResult(
                    argv=("ssh",),
                    returncode=255,
                    stderr="ssh: connect to host target.example.invalid port 22: Connection timed out",
                )
            ]
        ),
    )
    remote_sudo = SudoRunner(ssh_conn_fail, mode="always")
    with pytest.raises(ConnectivityError, match="Connection timed out"):
        remote_sudo.run(["systemctl", "status", "demo.service"])

    ssh_sudo_pw_fail = SshRunner(
        "target.example.invalid",
        inner=FakeCommandRunner(
            responses=[
                CommandResult(
                    argv=("ssh",),
                    returncode=1,
                    stderr="sudo: a password is required",
                )
            ]
        ),
    )
    remote_sudo_pw = SudoRunner(ssh_sudo_pw_fail, mode="always")
    with pytest.raises(PrivilegeError, match="NOPASSWD"):
        remote_sudo_pw.run(["systemctl", "status", "demo.service"])


def test_local_runner_and_dry_run_runner_behavior(tmp_path: Path) -> None:
    local = LocalRunner()
    assert isinstance(local, CommandRunner)

    res = local.run(
        [
            sys.executable,
            "-c",
            "import os, sys; print(os.environ['DEVFLOW_TEST_VAR']); "
            "print(sys.stdin.read().strip(), file=sys.stderr)",
        ],
        env={"DEVFLOW_TEST_VAR": "hello-env"},
        cwd=tmp_path,
        input_text="from-stdin\n",
    )
    assert res.returncode == 0
    assert res.stdout.strip() == "hello-env"
    assert res.stderr.strip() == "from-stdin"
    assert res.duration_s >= 0.0

    bad = local.run([sys.executable, "-c", "import sys; sys.exit(3)"], check=False)
    assert bad.returncode == 3

    with pytest.raises(CommandError) as exc_info:
        local.run([sys.executable, "-c", "import sys; sys.exit(4)"])
    assert exc_info.value.returncode == 4

    with pytest.raises(CommandError):
        local.run([sys.executable, "-c", "import time; time.sleep(1.0)"], timeout_s=0.05)

    seen: list[str] = []
    dry = DryRunRunner(on_command=seen.append)
    dry_res = dry.run(["echo", "hello world"])
    assert dry_res.returncode == 0
    assert seen == ["echo 'hello world'"]
    assert dry.recorded_commands == [("echo", "hello world")]


def test_tee_output_to_file_strips_ansi_sequences(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "run.log"
    orig_out = io.StringIO()
    orig_err = io.StringIO()

    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = orig_out, orig_err
    try:
        with tee_output_to_file(log_file):
            print("\x1b[1;32m[PASS]\x1b[0m build complete")
            print("\x1b[33m[WARN]\x1b[0m slow check", file=sys.stderr)
    finally:
        sys.stdout, sys.stderr = old_out, old_err

    assert "\x1b[1;32m" in orig_out.getvalue()
    assert "\x1b[33m" in orig_err.getvalue()

    captured = log_file.read_text(encoding="utf-8")
    assert "\x1b" not in captured
    assert "[PASS] build complete" in captured
    assert "[WARN] slow check" in captured
    assert strip_ansi("\x1b]0;title\x07plain") == "plain"


def test_terminal_presenter_plain_vs_ansi_badges() -> None:
    out_plain = io.StringIO()
    err_plain = io.StringIO()
    plain = TerminalPresenter(out_plain, err_plain, color=False, verbose=False)
    assert isinstance(plain, ConsolePresenter)

    plain.step("Inspecting workspace")
    plain.info("Loaded config /tmp/work/devflow.yaml")
    plain.warn("Stage verify is STALE")
    plain.error("Build failed")
    plain.render_result(
        "status",
        True,
        0,
        data={
            "artifact_path": "/tmp/work/out/report.md",
            "stages": {"analyze": "passed", "plan": "stale"},
        },
        warnings=("Verify pending",),
    )

    plain_stdout = out_plain.getvalue()
    plain_stderr = err_plain.getvalue()
    combined_plain = plain_stdout + plain_stderr

    assert "\x1b[" not in combined_plain
    assert not (_BOX_DRAWING_CHARS & set(combined_plain))
    assert "INFO" in plain_stdout
    assert "PASS" in plain_stdout
    assert "STALE" in plain_stdout
    assert "WARN" in combined_plain
    assert "FAIL" in plain_stderr
    assert "/tmp/work/out/report.md" in plain_stdout

    out_color = io.StringIO()
    err_color = io.StringIO()
    colored = TerminalPresenter(out_color, err_color, color=True, verbose=False)
    colored.info("hello")
    colored.warn("caution")
    colored.error("boom")
    colored.render_result(
        "verify",
        True,
        0,
        data={"stages": {"verify": "stale"}},
    )

    color_out = out_color.getvalue()
    color_err = err_color.getvalue()
    assert "\x1b[" in color_out
    assert "\x1b[" in color_err
    assert "PASS" in color_out
    assert "STALE" in color_out
    assert "INFO" in color_out
    assert "WARN" in color_err
    assert "FAIL" in color_err


def test_json_presenter_emits_single_valid_json_stdout_on_success_and_error() -> None:
    # Quiet mode (`verbose=False`): zero stderr diagnostics, pure single JSON on stdout.
    out_ok = io.StringIO()
    err_ok = io.StringIO()
    presenter_ok = JsonPresenter(out_ok, err_ok, verbose=False)
    assert isinstance(presenter_ok, ConsolePresenter)

    presenter_ok.step("Running step 1")
    presenter_ok.info("Diagnostic info")
    presenter_ok.render_result(
        "build",
        True,
        0,
        data={"artifact": Path("/tmp/out.bin"), "message": "\x1b[32mok\x1b[0m"},
    )

    assert err_ok.getvalue() == ""
    raw_ok = out_ok.getvalue()
    assert "\x1b[" not in raw_ok
    parsed_ok = json.loads(raw_ok)
    assert parsed_ok == {
        "schema_version": 1,
        "command": "build",
        "ok": True,
        "exit_code": 0,
        "data": {"artifact": "/tmp/out.bin", "message": "ok"},
        "warnings": [],
        "error": None,
    }

    # Verbose mode (`verbose=True`): step/info/warn/error go strictly to stderr, stdout stays pure JSON.
    out_err = io.StringIO()
    err_err = io.StringIO()
    presenter_err = JsonPresenter(out_err, err_err, verbose=True)

    presenter_err.step("Checking config")
    presenter_err.info("Loading overrides")
    presenter_err.warn("Deprecated option")
    presenter_err.error("Validation error")
    presenter_err.render_result(
        "deploy",
        False,
        2,
        data={"target": "lab-1"},
        warnings=("Verify skipped",),
        error={"kind": "privilege", "message": "\x1b[31mnopasswd required\x1b[0m"},
    )

    stderr_text = err_err.getvalue()
    assert "Checking config" in stderr_text
    assert "Loading overrides" in stderr_text
    assert "Deprecated option" in stderr_text
    assert "Validation error" in stderr_text

    raw_err_stdout = out_err.getvalue()
    assert "\x1b[" not in raw_err_stdout
    assert "Checking config" not in raw_err_stdout
    parsed_err = json.loads(raw_err_stdout)
    assert parsed_err["schema_version"] == 1
    assert parsed_err["command"] == "deploy"
    assert parsed_err["ok"] is False
    assert parsed_err["exit_code"] == 2
    assert parsed_err["data"] == {"target": "lab-1"}
    assert parsed_err["warnings"] == ["Deprecated option", "Verify skipped"]
    assert parsed_err["error"] == {"kind": "privilege", "message": "nopasswd required"}


def test_create_presenter_respects_json_no_color_and_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    json_p = create_presenter(
        as_json=True,
        no_color=False,
        verbose=True,
        stdout=_TtyStringIO(),
        stderr=io.StringIO(),
    )
    assert isinstance(json_p, JsonPresenter)

    non_tty_p = create_presenter(
        as_json=False,
        no_color=False,
        verbose=False,
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert isinstance(non_tty_p, RichPresenter)
    assert non_tty_p.color is False

    tty_p = create_presenter(
        as_json=False,
        no_color=False,
        verbose=False,
        stdout=_TtyStringIO(),
        stderr=io.StringIO(),
    )
    assert isinstance(tty_p, RichPresenter)
    assert tty_p.color is True

    no_color_flag_p = create_presenter(
        as_json=False,
        no_color=True,
        verbose=False,
        stdout=_TtyStringIO(),
        stderr=io.StringIO(),
    )
    assert isinstance(no_color_flag_p, RichPresenter)
    assert no_color_flag_p.color is False

    plain_p = create_presenter(
        as_json=False,
        no_color=False,
        verbose=False,
        stdout=_TtyStringIO(),
        stderr=io.StringIO(),
        use_rich=False,
    )
    assert isinstance(plain_p, TerminalPresenter)
    assert plain_p.color is True

    monkeypatch.setenv("NO_COLOR", "1")
    no_color_env_p = create_presenter(
        as_json=False,
        no_color=False,
        verbose=False,
        stdout=_TtyStringIO(),
        stderr=io.StringIO(),
    )
    assert isinstance(no_color_env_p, RichPresenter)
    assert no_color_env_p.color is False


def test_rich_presenter_streaming_live_status_and_tables() -> None:
    out = io.StringIO()
    err = io.StringIO()
    presenter = RichPresenter(out, err, color=False, verbose=False)
    assert isinstance(presenter, ConsolePresenter)

    presenter.step("Starting build")
    with presenter.live_status("Checking remote host..."):
        presenter.stream_line("[1/10] Compiling [module_a]\n")
        presenter.stream_line("[ERROR] raw bracket line\n", is_stderr=True)
    presenter.render_result(
        "verify",
        True,
        0,
        {
            "results": [{"suite": "api", "passed": True, "total": 4}],
            "stage": "stale",
        },
        warnings=["Minor warning"],
    )

    err_text = err.getvalue()
    assert "[INFO] Starting build" in err_text
    assert "[1/10] Compiling [module_a]" in err_text
    assert "[ERROR] raw bracket line" in err_text

    out_text = out.getvalue()
    assert "\x1b[" not in out_text
    assert "[PASS] verify (exit_code=0)" in out_text
    assert "results[0].suite" in out_text
    assert "[STALE]" in out_text
    assert "[WARN] Minor warning" in out_text


def test_local_runner_streams_stdout_and_stderr_in_real_time() -> None:
    runner = LocalRunner()
    streamed_out: list[str] = []
    streamed_err: list[str] = []

    with runner.stream_context(
        on_stdout=streamed_out.append,
        on_stderr=streamed_err.append,
    ):
        result = runner.run(
            [
                sys.executable,
                "-c",
                "import sys; print('line-1', flush=True); print('err-1', file=sys.stderr, flush=True); print('line-2', flush=True)",
            ]
        )

    assert result.returncode == 0
    assert result.stdout == "line-1\nline-2\n"
    assert result.stderr == "err-1\n"
    assert streamed_out == ["line-1\n", "line-2\n"]
    assert streamed_err == ["err-1\n"]
