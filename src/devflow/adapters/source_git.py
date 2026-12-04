"""Git source repository inspection adapter (local + optional remote SSH)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_port,
    require_str,
)
from devflow.domain.exceptions import CommandError, ConfigError, ConnectivityError
from devflow.domain.models import SourceStatus, TriageFinding
from devflow.infra.runner import DryRunRunner, LocalRunner, SshRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_GIT_OPTIONS: frozenset[str] = frozenset(
    {
        "repo_path",
        "remote_host",
        "remote_port",
        "remote_user",
        "remote_key_path",
        "remote_repo_path",
        "remote_log_glob",
    }
)

_FORBIDDEN_GLOB_CHARS: frozenset[str] = frozenset({";", "&", "|", "`", "$", "\n", "\r", ">", "<"})


@dataclass(frozen=True)
class GitSourceOptions:
    """Validated options for ``GitSourceAdapter``."""

    repo_path: str = "."
    remote_host: str = ""
    remote_port: int = 22
    remote_user: str = ""
    remote_key_path: str = ""
    remote_repo_path: str = ""
    remote_log_glob: str = ""


@dataclass(frozen=True)
class GitSourceSnapshot:
    """Detailed git local and optional remote inspection snapshot."""

    status: SourceStatus
    branch: str
    last_commit: str
    dirty_count: int
    remote_online: bool | None = None
    remote_dirty_count: int | None = None
    latest_remote_log: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize detailed snapshot fields into a JSON-safe dictionary."""
        return {
            "status": self.status.to_dict(),
            "branch": self.branch,
            "last_commit": self.last_commit,
            "dirty_count": self.dirty_count,
            "remote_online": self.remote_online,
            "remote_dirty_count": self.remote_dirty_count,
            "latest_remote_log": self.latest_remote_log,
        }


def _count_nonempty_lines(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.strip())


def _parse_latest_log_line(stdout: str) -> str:
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("total "):
            continue
        tokens = stripped.split()
        return tokens[-1] if tokens else ""
    return ""


class GitSourceAdapter:
    """``SourceAdapter`` inspecting local git state and optional remote SSH build workspace."""

    name: str = "git"

    def __init__(
        self,
        options: Mapping[str, Any] | GitSourceOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        ssh_runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, GitSourceOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = GitSourceOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._ssh_runner = ssh_runner
        self._project_root = Path(project_root) if project_root is not None else Path(".")

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> GitSourceOptions:
        """Strictly validate ``source.git`` options and return a frozen dataclass."""
        data = ensure_options_mapping(raw_options, context="source.git.options")
        reject_unknown_keys(data, _ALLOWED_GIT_OPTIONS, context="source.git.options")

        repo_path = require_str(
            data.get("repo_path", "."),
            field="source.git.options.repo_path",
            allow_empty=False,
        )
        remote_host = require_str(
            data.get("remote_host", ""),
            field="source.git.options.remote_host",
            allow_empty=True,
            allow_whitespace=False,
        )
        remote_port = require_port(
            data.get("remote_port", 22),
            field="source.git.options.remote_port",
        )
        remote_user = require_str(
            data.get("remote_user", ""),
            field="source.git.options.remote_user",
            allow_empty=True,
            allow_whitespace=False,
        )
        remote_key_path = require_str(
            data.get("remote_key_path", ""),
            field="source.git.options.remote_key_path",
            allow_empty=True,
        )
        remote_repo_path = require_str(
            data.get("remote_repo_path", ""),
            field="source.git.options.remote_repo_path",
            allow_empty=True,
        )
        remote_log_glob = require_str(
            data.get("remote_log_glob", ""),
            field="source.git.options.remote_log_glob",
            allow_empty=True,
        )
        if any(ch in _FORBIDDEN_GLOB_CHARS for ch in remote_log_glob):
            raise ConfigError(
                "Invalid characters in 'source.git.options.remote_log_glob'."
            )

        return GitSourceOptions(
            repo_path=repo_path,
            remote_host=remote_host,
            remote_port=remote_port,
            remote_user=remote_user,
            remote_key_path=remote_key_path,
            remote_repo_path=remote_repo_path,
            remote_log_glob=remote_log_glob,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | GitSourceOptions | None
    ) -> GitSourceOptions:
        if options is None:
            return self.options
        if isinstance(options, GitSourceOptions):
            return options
        return self.validate_options(options)

    def _resolve_repo_dir(self, project_root: Path, opts: GitSourceOptions) -> Path:
        raw_path = Path(opts.repo_path)
        if raw_path.is_absolute():
            return raw_path
        return (project_root / raw_path).resolve()

    def _get_ssh_runner(self, opts: GitSourceOptions) -> CommandRunner:
        if self._ssh_runner is not None:
            return self._ssh_runner
        return SshRunner(
            opts.remote_host,
            user=opts.remote_user or None,
            port=opts.remote_port,
            identity_file=opts.remote_key_path or None,
            inner=self.runner,
        )

    def inspect_details(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | GitSourceOptions | None = None,
    ) -> GitSourceSnapshot:
        """Inspect local git repository and optional remote SSH workspace."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)
        repo_dir = self._resolve_repo_dir(root, opts)
        is_dry = isinstance(self.runner, DryRunRunner)

        branch_res = self.runner.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            check=True,
        )
        branch = branch_res.stdout.strip()

        commit_res = self.runner.run(
            ["git", "log", "-1", "--oneline"],
            cwd=repo_dir,
            check=True,
        )
        last_commit = commit_res.stdout.strip()

        status_res = self.runner.run(
            ["git", "status", "-s", "-uno"],
            cwd=repo_dir,
            check=True,
        )
        dirty_count = _count_nonempty_lines(status_res.stdout)

        remote_online: bool | None = None
        remote_dirty_count: int | None = None
        latest_remote_log = ""

        if opts.remote_host:
            ssh = self._get_ssh_runner(opts)
            try:
                probe_res = ssh.run(["echo", "OK"], check=True)
                remote_online = is_dry or ("OK" in probe_res.stdout)
            except (ConnectivityError, CommandError):
                remote_online = False

            if remote_online:
                if opts.remote_repo_path:
                    try:
                        remote_status_res = ssh.run(
                            ["git", "status", "-s", "-uno"],
                            cwd=opts.remote_repo_path,
                            check=True,
                        )
                        remote_dirty_count = _count_nonempty_lines(remote_status_res.stdout)
                    except ConnectivityError:
                        remote_online = False
                    except CommandError:
                        remote_dirty_count = None

                if remote_online and opts.remote_log_glob:
                    try:
                        log_res = ssh.run(
                            ["sh", "-c", f"ls -lt {opts.remote_log_glob} | head -n 1"],
                            cwd=opts.remote_repo_path or None,
                            check=True,
                        )
                        latest_remote_log = _parse_latest_log_line(log_res.stdout)
                    except ConnectivityError:
                        remote_online = False
                    except CommandError:
                        latest_remote_log = ""

        head_sha = last_commit.split()[0] if last_commit else ""
        summary_parts = [
            f"branch={branch or 'unknown'}",
            f"last_commit={last_commit or 'none'}",
            f"dirty_count={dirty_count}",
        ]
        if remote_online is not None:
            summary_parts.append(f"remote_online={remote_online}")
        if remote_dirty_count is not None:
            summary_parts.append(f"remote_dirty_count={remote_dirty_count}")
        if latest_remote_log:
            summary_parts.append(f"latest_remote_log={latest_remote_log}")

        status = SourceStatus(
            name=self.name,
            path=str(repo_dir),
            branch=branch,
            head_sha=head_sha,
            dirty=dirty_count > 0,
            summary="; ".join(summary_parts),
        )
        return GitSourceSnapshot(
            status=status,
            branch=branch,
            last_commit=last_commit,
            dirty_count=dirty_count,
            remote_online=remote_online,
            remote_dirty_count=remote_dirty_count,
            latest_remote_log=latest_remote_log,
        )

    def inspect_status(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> SourceStatus:
        """Inspect source workspace and return a domain ``SourceStatus``."""
        return self.inspect_details(project_root, options).status

    def collect_triage(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> tuple[TriageFinding, ...]:
        """Collect structured triage warnings from local/remote git workspace state."""
        details = self.inspect_details(project_root, options)
        findings: list[TriageFinding] = []
        if details.dirty_count > 0:
            findings.append(
                TriageFinding(
                    source=self.name,
                    severity="warning",
                    title="Local git working tree has uncommitted changes",
                    detail=f"dirty_count={details.dirty_count} in {details.status.path}",
                    path=details.status.path,
                )
            )
        if details.remote_online is False:
            findings.append(
                TriageFinding(
                    source=self.name,
                    severity="warning",
                    title="Remote source host is unreachable",
                    detail=f"SSH probe failed for remote host",
                )
            )
        elif details.remote_dirty_count is not None and details.remote_dirty_count > 0:
            findings.append(
                TriageFinding(
                    source=self.name,
                    severity="warning",
                    title="Remote git working tree has uncommitted changes",
                    detail=f"remote_dirty_count={details.remote_dirty_count}",
                )
            )
        return tuple(findings)


__all__ = ["GitSourceAdapter", "GitSourceOptions", "GitSourceSnapshot"]
