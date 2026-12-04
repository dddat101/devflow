"""Subprocess, SSH, sudo, dry-run, and fake implementations of ``CommandRunner``."""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from devflow.domain.exceptions import (
    CommandError,
    ConfigError,
    ConnectivityError,
    PrivilegeError,
)
from devflow.ports.runner import CommandResult, CommandRunner

_VALID_SUDO_MODES: frozenset[str] = frozenset({"auto", "always", "never"})
_SUDO_PRIVILEGE_MARKERS: tuple[str, ...] = (
    "password is required",
    "terminal is required",
    "not allowed",
    "no tty present",
    "unable to read password",
    "askpass",
)


def _normalize_argv(argv: Sequence[str], *, label: str = "Command argv") -> tuple[str, ...]:
    cmd_argv = tuple(str(arg) for arg in argv)
    if not cmd_argv:
        raise ConfigError(f"{label} must not be empty.")
    return cmd_argv


def _coerce_stream_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _is_sudo_privilege_failure(returncode: int, stderr: str) -> bool:
    lower_err = stderr.lower()
    if any(marker in lower_err for marker in _SUDO_PRIVILEGE_MARKERS):
        return True
    return returncode == 1 and "sudo" in lower_err and "password" in lower_err


class LocalRunner:
    """Execute commands on the local host with optional real-time line streaming."""

    def __init__(
        self,
        *,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
    ) -> None:
        self._on_stdout = on_stdout
        self._on_stderr = on_stderr

    @contextmanager
    def stream_context(
        self,
        *,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
    ) -> Iterator[None]:
        """Temporarily attach live stdout/stderr line callbacks for child commands."""
        prev_out, prev_err = self._on_stdout, self._on_stderr
        self._on_stdout = on_stdout
        self._on_stderr = on_stderr
        try:
            yield
        finally:
            self._on_stdout = prev_out
            self._on_stderr = prev_err

    def _run_streaming(
        self,
        cmd_argv: tuple[str, ...],
        *,
        timeout_s: float | None,
        merged_env: dict[str, str] | None,
        cwd: str | Path | None,
        input_text: str | None,
    ) -> tuple[int, str, str]:
        try:
            proc = subprocess.Popen(
                list(cmd_argv),
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=merged_env,
                cwd=str(cwd) if cwd is not None else None,
            )
        except OSError as exc:
            raise CommandError(
                f"Failed to execute command {cmd_argv[0]!r}: {exc}",
                argv=cmd_argv,
                returncode=127,
                stdout="",
                stderr=str(exc),
            ) from exc

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        def _drain(
            stream: object,
            sink: list[str],
            callback: Callable[[str], None] | None,
        ) -> None:
            if stream is None:
                return
            try:
                for line in iter(stream.readline, ""):  # type: ignore[attr-defined]
                    sink.append(line)
                    if callback is not None:
                        callback(line)
            finally:
                try:
                    stream.close()  # type: ignore[attr-defined]
                except OSError:
                    pass

        t_out = threading.Thread(
            target=_drain,
            args=(proc.stdout, stdout_chunks, self._on_stdout),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain,
            args=(proc.stderr, stderr_chunks, self._on_stderr),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        if input_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_text)
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        try:
            returncode = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait()
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise CommandError(
                f"Command timed out after {timeout_s}s: {self.format_command(cmd_argv)}",
                argv=cmd_argv,
                returncode=124,
                stdout="".join(stdout_chunks),
                stderr="".join(stderr_chunks),
            ) from exc
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            t_out.join(timeout=0.5)
            t_err.join(timeout=0.5)
            raise

        t_out.join()
        t_err.join()
        return returncode, "".join(stdout_chunks), "".join(stderr_chunks)

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        """Execute ``argv`` locally and return a ``CommandResult``."""
        cmd_argv = _normalize_argv(argv)
        merged_env: dict[str, str] | None = None
        if env is not None:
            merged_env = {**os.environ, **{str(k): str(v) for k, v in env.items()}}

        started = time.monotonic()
        if self._on_stdout is not None or self._on_stderr is not None:
            returncode, out_text, err_text = self._run_streaming(
                cmd_argv,
                timeout_s=timeout_s,
                merged_env=merged_env,
                cwd=cwd,
                input_text=input_text,
            )
        else:
            try:
                proc = subprocess.run(
                    list(cmd_argv),
                    input=input_text,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=timeout_s,
                    env=merged_env,
                    cwd=str(cwd) if cwd is not None else None,
                )
            except subprocess.TimeoutExpired as exc:
                raise CommandError(
                    f"Command timed out after {timeout_s}s: {self.format_command(cmd_argv)}",
                    argv=cmd_argv,
                    returncode=124,
                    stdout=_coerce_stream_text(exc.stdout),
                    stderr=_coerce_stream_text(exc.stderr),
                ) from exc
            except OSError as exc:
                raise CommandError(
                    f"Failed to execute command {cmd_argv[0]!r}: {exc}",
                    argv=cmd_argv,
                    returncode=127,
                    stdout="",
                    stderr=str(exc),
                ) from exc
            returncode = proc.returncode
            out_text = proc.stdout or ""
            err_text = proc.stderr or ""

        duration_s = time.monotonic() - started
        result = CommandResult(
            argv=cmd_argv,
            returncode=returncode,
            stdout=out_text,
            stderr=err_text,
            duration_s=duration_s,
        )
        if check and result.returncode != 0:
            raise CommandError(
                argv=result.argv,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            )
        return result

    def format_command(self, argv: Sequence[str]) -> str:
        """Format ``argv`` into a shell-safe display string."""
        return shlex.join(str(arg) for arg in argv)


class SshRunner:
    """Execute commands on a remote host via non-interactive OpenSSH."""

    def __init__(
        self,
        target: str,
        *,
        user: str | None = None,
        port: int | None = None,
        identity_file: str | Path | None = None,
        ssh_options: Sequence[str] = (),
        connect_timeout_s: int | None = None,
        ssh_binary: str = "ssh",
        inner: CommandRunner | None = None,
    ) -> None:
        if not isinstance(target, str) or not target.strip() or any(c.isspace() for c in target):
            raise ConfigError(f"Invalid SSH target: {target!r}")
        if user is not None:
            if not isinstance(user, str) or not user.strip() or any(c.isspace() for c in user):
                raise ConfigError(f"Invalid SSH user: {user!r}")
            if "@" in target:
                raise ConfigError(
                    f"SSH target {target!r} must not include '@' when 'user' is also provided."
                )
            destination = f"{user}@{target}"
        else:
            destination = target

        if port is not None and (isinstance(port, bool) or port <= 0 or port > 65535):
            raise ConfigError(f"Invalid SSH port: {port!r}")
        if connect_timeout_s is not None and (
            isinstance(connect_timeout_s, bool) or connect_timeout_s <= 0
        ):
            raise ConfigError(f"Invalid SSH connect_timeout_s: {connect_timeout_s!r}")

        self.target = target
        self.user = user
        self.destination = destination
        self.port = port
        self.identity_file = Path(identity_file) if identity_file is not None else None
        self.ssh_options = tuple(str(opt) for opt in ssh_options)
        self.connect_timeout_s = connect_timeout_s
        self.ssh_binary = ssh_binary
        self.inner: CommandRunner = inner if inner is not None else LocalRunner()

    def build_ssh_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[str, ...]:
        """Construct the ``ssh`` command line with ``BatchMode=yes`` and ``shlex.join``."""
        remote_argv = _normalize_argv(argv, label="Remote command argv")
        ssh_argv: list[str] = [self.ssh_binary, "-o", "BatchMode=yes"]

        if self.port is not None:
            ssh_argv.extend(["-p", str(self.port)])
        if self.identity_file is not None:
            ssh_argv.extend(["-i", str(self.identity_file)])
        if self.connect_timeout_s is not None:
            ssh_argv.extend(["-o", f"ConnectTimeout={self.connect_timeout_s}"])
        if self.ssh_options:
            ssh_argv.extend(self.ssh_options)

        if env:
            env_parts: list[str] = []
            for key, value in env.items():
                k = str(key)
                if not k or "=" in k or any(c.isspace() for c in k):
                    raise ConfigError(f"Invalid environment variable name: {key!r}")
                env_parts.append(f"{k}={str(value)}")
            remote_parts = ["env", *env_parts, *remote_argv]
        else:
            remote_parts = list(remote_argv)

        remote_command = shlex.join(remote_parts)
        if cwd is not None:
            remote_command = f"cd {shlex.quote(str(cwd))} && {remote_command}"

        ssh_argv.append(self.destination)
        ssh_argv.append(remote_command)
        return tuple(ssh_argv)

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        """Execute ``argv`` on the remote host via ``ssh -o BatchMode=yes``."""
        ssh_argv = self.build_ssh_argv(argv, cwd=cwd, env=env)
        result = self.inner.run(
            ssh_argv,
            check=False,
            timeout_s=timeout_s,
            env=None,
            cwd=None,
            input_text=input_text,
        )
        if check and result.returncode != 0:
            if result.returncode == 255:
                detail = result.stderr.strip() or f"SSH connection failed for {self.destination}"
                raise ConnectivityError(detail)
            raise CommandError(
                argv=result.argv or ssh_argv,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            )
        return result

    def format_command(self, argv: Sequence[str]) -> str:
        """Format the full ``ssh`` invocation into a shell-safe display string."""
        return self.inner.format_command(self.build_ssh_argv(argv))


class SudoRunner:
    """Wrap an inner ``CommandRunner`` with conditional ``sudo`` elevation."""

    def __init__(
        self,
        inner: CommandRunner,
        mode: str = "auto",
        non_interactive: bool = True,
        euid_fn: Callable[[], int] = os.geteuid,
    ) -> None:
        if mode not in _VALID_SUDO_MODES:
            raise ConfigError(
                f"Invalid sudo mode {mode!r}; expected one of {sorted(_VALID_SUDO_MODES)}."
            )
        self.inner = inner
        self.mode = mode
        self.non_interactive = bool(non_interactive)
        self.euid_fn = euid_fn

    def _should_wrap(self) -> bool:
        if self.mode == "always":
            return True
        if self.mode == "never":
            return False
        return self.euid_fn() != 0

    def _wrap_argv(self, argv: Sequence[str]) -> tuple[tuple[str, ...], bool]:
        cmd_argv = _normalize_argv(argv)
        if not self._should_wrap():
            return cmd_argv, False
        if cmd_argv[0] == "sudo":
            return cmd_argv, True
        prefix = ("sudo", "-n") if self.non_interactive else ("sudo",)
        return prefix + cmd_argv, True

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        """Execute ``argv`` directly or via ``sudo`` according to ``mode``."""
        wrapped_argv, using_sudo = self._wrap_argv(argv)
        try:
            result = self.inner.run(
                wrapped_argv,
                check=check,
                timeout_s=timeout_s,
                env=env,
                cwd=cwd,
                input_text=input_text,
            )
        except CommandError as exc:
            if using_sudo and _is_sudo_privilege_failure(exc.returncode, exc.stderr):
                raise self._privilege_error(argv, exc.stderr) from exc
            raise

        if result.returncode != 0:
            if using_sudo and _is_sudo_privilege_failure(result.returncode, result.stderr):
                if check:
                    raise self._privilege_error(argv, result.stderr)
            elif check:
                raise CommandError(
                    argv=result.argv or wrapped_argv,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                )
        return result

    def _privilege_error(self, original_argv: Sequence[str], stderr: str) -> PrivilegeError:
        cmd_display = self.inner.format_command(_normalize_argv(original_argv))
        detail = stderr.strip() or "a password is required"
        return PrivilegeError(
            f"Non-interactive sudo failed for `{cmd_display}` ({detail}). "
            "Configure passwordless sudo (NOPASSWD) in /etc/sudoers.d/ for the required "
            "command or run with elevated privileges."
        )

    def format_command(self, argv: Sequence[str]) -> str:
        """Format the effective command (with ``sudo`` if active)."""
        wrapped_argv, _ = self._wrap_argv(argv)
        return self.inner.format_command(wrapped_argv)


class DryRunRunner:
    """No-op ``CommandRunner`` that records commands without executing them."""

    def __init__(
        self,
        *,
        on_command: Callable[[str], None] | None = None,
        inner: CommandRunner | None = None,
    ) -> None:
        self._on_command = on_command
        self._inner = inner
        self.recorded_commands: list[tuple[str, ...]] = []
        self.formatted_commands: list[str] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        """Record ``argv`` without running it and return exit code 0."""
        del check, timeout_s, env, cwd, input_text
        cmd_argv = _normalize_argv(argv)
        self.recorded_commands.append(cmd_argv)
        formatted = self.format_command(cmd_argv)
        self.formatted_commands.append(formatted)
        if self._on_command is not None:
            self._on_command(formatted)
        return CommandResult(
            argv=cmd_argv,
            returncode=0,
            stdout="",
            stderr="",
            duration_s=0.0,
        )

    def format_command(self, argv: Sequence[str]) -> str:
        """Format ``argv`` into a shell-safe display string."""
        if self._inner is not None:
            return self._inner.format_command(argv)
        return shlex.join(str(arg) for arg in argv)


@dataclass(frozen=True)
class RecordedCall:
    """Captured invocation metadata stored by ``FakeCommandRunner``."""

    argv: tuple[str, ...]
    check: bool
    timeout_s: float | None
    env: Mapping[str, str] | None
    cwd: str | Path | None
    input_text: str | None


class FakeCommandRunner:
    """Deterministic in-memory ``CommandRunner`` fake for unit tests."""

    def __init__(
        self,
        responses: Sequence[CommandResult | Exception] = (),
        *,
        handler: Callable[[tuple[str, ...]], CommandResult] | None = None,
        default_returncode: int = 0,
        default_stdout: str = "",
        default_stderr: str = "",
    ) -> None:
        self._responses: deque[CommandResult | Exception] = deque(responses)
        self._handler = handler
        self.default_returncode = default_returncode
        self.default_stdout = default_stdout
        self.default_stderr = default_stderr
        self.calls: list[RecordedCall] = []

    def add_response(
        self,
        *,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        argv: Sequence[str] = (),
    ) -> None:
        """Append a scripted ``CommandResult`` to the FIFO queue."""
        self._responses.append(
            CommandResult(
                argv=tuple(str(a) for a in argv),
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )
        )

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        """Record the invocation and return the next scripted or default outcome."""
        cmd_argv = _normalize_argv(argv)
        self.calls.append(
            RecordedCall(
                argv=cmd_argv,
                check=check,
                timeout_s=timeout_s,
                env=env,
                cwd=cwd,
                input_text=input_text,
            )
        )

        if self._responses:
            item = self._responses.popleft()
            if isinstance(item, Exception):
                raise item
            result = (
                item
                if item.argv
                else CommandResult(
                    argv=cmd_argv,
                    returncode=item.returncode,
                    stdout=item.stdout,
                    stderr=item.stderr,
                    duration_s=item.duration_s,
                )
            )
        elif self._handler is not None:
            result = self._handler(cmd_argv)
        else:
            result = CommandResult(
                argv=cmd_argv,
                returncode=self.default_returncode,
                stdout=self.default_stdout,
                stderr=self.default_stderr,
                duration_s=0.0,
            )

        if check and result.returncode != 0:
            raise CommandError(
                argv=result.argv or cmd_argv,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            )
        return result

    def format_command(self, argv: Sequence[str]) -> str:
        """Format ``argv`` into a shell-safe display string."""
        return shlex.join(str(arg) for arg in argv)


__all__ = [
    "DryRunRunner",
    "FakeCommandRunner",
    "LocalRunner",
    "RecordedCall",
    "SshRunner",
    "SudoRunner",
]
