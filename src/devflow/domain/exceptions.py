"""Domain exceptions and process exit codes for devflow."""

from __future__ import annotations

from collections.abc import Iterable
from enum import IntEnum


class ExitCode(IntEnum):
    """Canonical CLI exit codes mapped from domain exceptions."""

    SUCCESS = 0
    EXECUTION_ERROR = 1
    CONFIG_OR_PRIVILEGE_ERROR = 2
    GATE_BLOCKED = 3
    CONNECTIVITY_ERROR = 4


class DevflowError(Exception):
    """Base domain exception carrying a deterministic exit code and error kind."""

    exit_code: int = int(ExitCode.EXECUTION_ERROR)
    error_kind: str = "execution"

    def __init__(
        self,
        message: str = "",
        *,
        exit_code: int | None = None,
        error_kind: str | None = None,
    ) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = int(exit_code)
        if error_kind is not None:
            self.error_kind = error_kind


class ExecutionError(DevflowError):
    """Raised when a build, deploy, test, or local command fails."""

    exit_code: int = int(ExitCode.EXECUTION_ERROR)
    error_kind: str = "execution"


class ConfigError(DevflowError):
    """Raised when configuration or persisted state schema is invalid."""

    exit_code: int = int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR)
    error_kind: str = "config"


class PrivilegeError(DevflowError):
    """Raised when an operation lacks required host or target privileges."""

    exit_code: int = int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR)
    error_kind: str = "privilege"


class GateBlockedError(DevflowError):
    """Raised when a workflow stage gate blocks progression."""

    exit_code: int = int(ExitCode.GATE_BLOCKED)
    error_kind: str = "gate_blocked"


class ConnectivityError(DevflowError):
    """Raised when a remote host or external endpoint cannot be reached."""

    exit_code: int = int(ExitCode.CONNECTIVITY_ERROR)
    error_kind: str = "connectivity"


class CommandError(ExecutionError):
    """Execution error capturing failing command arguments and output streams."""

    def __init__(
        self,
        message: str = "",
        *,
        argv: Iterable[str] = (),
        returncode: int = 1,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        self.argv: tuple[str, ...] = tuple(argv)
        self.returncode: int = int(returncode)
        self.stdout: str = stdout
        self.stderr: str = stderr
        if not message:
            cmd = " ".join(self.argv) if self.argv else "<unknown>"
            message = f"Command failed with exit code {self.returncode}: {cmd}"
        super().__init__(message)


__all__ = [
    "CommandError",
    "ConfigError",
    "ConnectivityError",
    "DevflowError",
    "ExecutionError",
    "ExitCode",
    "GateBlockedError",
    "PrivilegeError",
]
