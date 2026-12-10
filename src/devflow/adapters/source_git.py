"""Git source repository inspection adapter (local + optional remote SSH)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_bool,
    require_port,
    require_str,
)
from devflow.domain.exceptions import CommandError, ConfigError, ConnectivityError
from devflow.domain.models import GitCommandResult, SourceStatus, TriageFinding
from devflow.infra.runner import DryRunRunner, LocalRunner, SshRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_REPO_OPTIONS: frozenset[str] = frozenset(
    {
        "repo_path",
        "prefer_remote",
        "remote_host",
        "remote_port",
        "remote_user",
        "remote_key_path",
        "remote_repo_path",
        "remote_log_glob",
    }
)
_ALLOWED_GIT_OPTIONS: frozenset[str] = _ALLOWED_REPO_OPTIONS | frozenset({"repos"})

_FORBIDDEN_GLOB_CHARS: frozenset[str] = frozenset({";", "&", "|", "`", "$", "\n", "\r", ">", "<"})
_VALID_GIT_TARGETS: frozenset[str] = frozenset({"auto", "local", "remote"})
_GIT_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--exec-path",
        "--config-env",
    }
)


@dataclass(frozen=True)
class GitSourceOptions:
    """Validated options for ``GitSourceAdapter``."""

    repo_path: str = "."
    prefer_remote: bool = False
    remote_host: str = ""
    remote_port: int = 22
    remote_user: str = ""
    remote_key_path: str = ""
    remote_repo_path: str = ""
    remote_log_glob: str = ""
    repos: Mapping[str, GitSourceOptions] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True)
class GitSourceSnapshot:
    """Detailed git local and optional remote inspection snapshot."""

    status: SourceStatus
    branch: str
    last_commit: str
    dirty_count: int
    source_mode: str = "local"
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
            "source_mode": self.source_mode,
            "remote_online": self.remote_online,
            "remote_dirty_count": self.remote_dirty_count,
            "latest_remote_log": self.latest_remote_log,
        }


def _has_short_flag(tokens: Sequence[str], flag_char: str) -> bool:
    for token in tokens:
        if token.startswith("-") and not token.startswith("--") and len(token) > 1:
            if flag_char in token[1:]:
                return True
    return False


def find_destructive_git_reason(git_args: Sequence[str]) -> str | None:
    """Return a human-readable reason if ``git_args`` invokes a destructive operation."""
    idx = 0
    total = len(git_args)
    while idx < total:
        token = git_args[idx]
        if token == "--":
            return None
        if token.startswith("-"):
            if token in _GIT_GLOBAL_VALUE_FLAGS:
                idx += 2
            else:
                idx += 1
            continue
        break

    if idx >= total:
        return None

    subcmd = git_args[idx].strip().lower()
    sub_args = list(git_args[idx + 1 :])
    if "--" in sub_args:
        dd_idx = sub_args.index("--")
        before_dd = sub_args[:dd_idx]
        has_dd = True
    else:
        before_dd = sub_args
        has_dd = False

    if subcmd == "reset":
        if "--hard" in before_dd:
            return "git reset --hard"
        if "--merge" in before_dd:
            return "git reset --merge"
    elif subcmd == "checkout":
        if has_dd:
            return "git checkout -- <path>"
        if "--force" in before_dd or _has_short_flag(before_dd, "f"):
            return "git checkout --force"
    elif subcmd == "restore":
        has_staged = "--staged" in before_dd or _has_short_flag(before_dd, "S")
        has_worktree = "--worktree" in before_dd or _has_short_flag(before_dd, "W")
        if has_worktree or not has_staged:
            return "git restore (worktree discard)"
    elif subcmd == "clean":
        is_dry = "--dry-run" in before_dd or _has_short_flag(before_dd, "n")
        has_force = "--force" in before_dd or _has_short_flag(before_dd, "f")
        if has_force and not is_dry:
            return "git clean --force"
    elif subcmd == "push":
        if (
            any(
                token in {"--force", "--force-with-lease", "--force-if-includes"}
                or token.startswith("--force-with-lease=")
                for token in before_dd
            )
            or _has_short_flag(before_dd, "f")
        ):
            return "git push --force"
        if any(not token.startswith("-") and token.startswith("+") for token in before_dd):
            return "git push +<refspec> (force refspec)"
    elif subcmd == "commit":
        if "--amend" in before_dd:
            return "git commit --amend"
    elif subcmd == "branch":
        if _has_short_flag(before_dd, "D"):
            return "git branch -D"
    elif subcmd == "rebase":
        return "git rebase"
    elif subcmd in {"filter-branch", "filter-repo"}:
        return f"git {subcmd}"
    elif subcmd == "stash":
        positional = [token for token in before_dd if not token.startswith("-")]
        if positional and positional[0] in {"drop", "clear"}:
            return f"git stash {positional[0]}"

    return None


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
    def _validate_single_repo(
        data: Mapping[str, Any],
        *,
        context: str,
        default_remote_host: str = "",
        default_remote_port: int = 22,
        default_remote_user: str = "",
        default_remote_key_path: str = "",
    ) -> GitSourceOptions:
        repo_path = require_str(
            data.get("repo_path", "."),
            field=f"{context}.repo_path",
            allow_empty=False,
        )
        prefer_remote = require_bool(
            data.get("prefer_remote", False),
            field=f"{context}.prefer_remote",
        )
        remote_host = require_str(
            data.get("remote_host", default_remote_host),
            field=f"{context}.remote_host",
            allow_empty=True,
            allow_whitespace=False,
        )
        remote_port = require_port(
            data.get("remote_port", default_remote_port),
            field=f"{context}.remote_port",
        )
        remote_user = require_str(
            data.get("remote_user", default_remote_user),
            field=f"{context}.remote_user",
            allow_empty=True,
            allow_whitespace=False,
        )
        remote_key_path = require_str(
            data.get("remote_key_path", default_remote_key_path),
            field=f"{context}.remote_key_path",
            allow_empty=True,
        )
        remote_repo_path = require_str(
            data.get("remote_repo_path", ""),
            field=f"{context}.remote_repo_path",
            allow_empty=True,
        )
        remote_log_glob = require_str(
            data.get("remote_log_glob", ""),
            field=f"{context}.remote_log_glob",
            allow_empty=True,
        )
        if any(ch in _FORBIDDEN_GLOB_CHARS for ch in remote_log_glob):
            raise ConfigError(f"Invalid characters in '{context}.remote_log_glob'.")
        if prefer_remote and (not remote_host or not remote_repo_path):
            raise ConfigError(
                f"'{context}.prefer_remote=true' requires both "
                "'remote_host' and 'remote_repo_path'."
            )

        return GitSourceOptions(
            repo_path=repo_path,
            prefer_remote=prefer_remote,
            remote_host=remote_host,
            remote_port=remote_port,
            remote_user=remote_user,
            remote_key_path=remote_key_path,
            remote_repo_path=remote_repo_path,
            remote_log_glob=remote_log_glob,
        )

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> GitSourceOptions:
        """Strictly validate ``source.git`` options and return a frozen dataclass."""
        data = ensure_options_mapping(raw_options, context="source.git.options")
        reject_unknown_keys(data, _ALLOWED_GIT_OPTIONS, context="source.git.options")

        primary = GitSourceAdapter._validate_single_repo(
            data,
            context="source.git.options",
        )

        raw_repos = data.get("repos")
        parsed_repos: dict[str, GitSourceOptions] = {}
        if raw_repos is not None:
            repos_map = ensure_options_mapping(raw_repos, context="source.git.options.repos")
            for raw_name, raw_entry in repos_map.items():
                if not isinstance(raw_name, str) or not raw_name.strip() or any(
                    ch.isspace() for ch in raw_name
                ):
                    raise ConfigError(
                        f"Invalid repository name in 'source.git.options.repos': {raw_name!r}"
                    )
                repo_name = raw_name.strip()
                entry_ctx = f"source.git.options.repos.{repo_name}"
                entry_map = ensure_options_mapping(raw_entry, context=entry_ctx)
                reject_unknown_keys(entry_map, _ALLOWED_REPO_OPTIONS, context=entry_ctx)
                parsed_repos[repo_name] = GitSourceAdapter._validate_single_repo(
                    entry_map,
                    context=entry_ctx,
                    default_remote_host=primary.remote_host,
                    default_remote_port=primary.remote_port,
                    default_remote_user=primary.remote_user,
                    default_remote_key_path=primary.remote_key_path,
                )

        return GitSourceOptions(
            repo_path=primary.repo_path,
            prefer_remote=primary.prefer_remote,
            remote_host=primary.remote_host,
            remote_port=primary.remote_port,
            remote_user=primary.remote_user,
            remote_key_path=primary.remote_key_path,
            remote_repo_path=primary.remote_repo_path,
            remote_log_glob=primary.remote_log_glob,
            repos=MappingProxyType(parsed_repos),
        )

    @staticmethod
    def _select_repo_options(
        opts: GitSourceOptions,
        repo: str | None,
    ) -> GitSourceOptions:
        if repo is None or not repo.strip():
            return opts
        key = repo.strip()
        selected = opts.repos.get(key)
        if selected is None:
            available = ", ".join(sorted(opts.repos.keys())) or "(none)"
            raise ConfigError(
                f"Unknown source repository '{key}'. Configured named repos: {available}"
            )
        return selected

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

    def _get_ssh_runner(
        self,
        opts: GitSourceOptions,
        *,
        inner: CommandRunner | None = None,
    ) -> CommandRunner:
        if self._ssh_runner is not None and inner is None:
            return self._ssh_runner
        return SshRunner(
            opts.remote_host,
            user=opts.remote_user or None,
            port=opts.remote_port,
            identity_file=opts.remote_key_path or None,
            inner=inner if inner is not None else self.runner,
        )

    def _inspect_latest_remote_log(
        self,
        ssh: CommandRunner,
        opts: GitSourceOptions,
    ) -> tuple[str, bool]:
        if not opts.remote_log_glob:
            return "", True
        try:
            log_res = ssh.run(
                ["sh", "-c", f"ls -lt {opts.remote_log_glob} | head -n 1"],
                cwd=opts.remote_repo_path or None,
                check=True,
            )
            return _parse_latest_log_line(log_res.stdout), True
        except ConnectivityError:
            return "", False
        except CommandError:
            return "", True

    def inspect_details(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | GitSourceOptions | None = None,
    ) -> GitSourceSnapshot:
        """Inspect local git repository and optional remote SSH workspace."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)
        is_dry = isinstance(self.runner, DryRunRunner)

        if opts.prefer_remote:
            if not opts.remote_host or not opts.remote_repo_path:
                raise ConfigError(
                    "'source.git.options.prefer_remote=true' requires both "
                    "'remote_host' and 'remote_repo_path'."
                )
            ssh = self._get_ssh_runner(opts)
            branch_res = ssh.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=opts.remote_repo_path,
                check=True,
            )
            branch = branch_res.stdout.strip()

            commit_res = ssh.run(
                ["git", "log", "-1", "--oneline"],
                cwd=opts.remote_repo_path,
                check=True,
            )
            last_commit = commit_res.stdout.strip()

            status_res = ssh.run(
                ["git", "status", "-s", "-uno"],
                cwd=opts.remote_repo_path,
                check=True,
            )
            dirty_count = _count_nonempty_lines(status_res.stdout)
            remote_dirty_count: int | None = dirty_count
            latest_remote_log, remote_ok = self._inspect_latest_remote_log(ssh, opts)
            remote_online: bool | None = True if remote_ok else False
            status_path = f"{opts.remote_host}:{opts.remote_repo_path}"
            source_mode = "remote"
        else:
            repo_dir = self._resolve_repo_dir(root, opts)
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

            remote_online = None
            remote_dirty_count = None
            latest_remote_log = ""
            status_path = str(repo_dir)
            source_mode = "local"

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
                        latest_remote_log, log_online = self._inspect_latest_remote_log(ssh, opts)
                        if not log_online:
                            remote_online = False

        head_sha = last_commit.split()[0] if last_commit else ""
        summary_parts = [
            f"branch={branch or 'unknown'}",
            f"last_commit={last_commit or 'none'}",
            f"dirty_count={dirty_count}",
        ]
        if source_mode == "remote":
            summary_parts.append("mode=remote_ssh")
        if remote_online is not None:
            summary_parts.append(f"remote_online={remote_online}")
        if remote_dirty_count is not None:
            summary_parts.append(f"remote_dirty_count={remote_dirty_count}")
        if latest_remote_log:
            summary_parts.append(f"latest_remote_log={latest_remote_log}")

        status = SourceStatus(
            name=self.name,
            path=status_path,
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
            source_mode=source_mode,
            remote_online=remote_online,
            remote_dirty_count=remote_dirty_count,
            latest_remote_log=latest_remote_log,
        )

    def run_git(
        self,
        git_args: Sequence[str],
        project_root: Path | None = None,
        options: Mapping[str, Any] | GitSourceOptions | None = None,
        *,
        repo: str | None = None,
        target: str = "auto",
        allow_destructive: bool = False,
        dry_run: bool = False,
    ) -> GitCommandResult:
        """Execute a git command on the remote SSH repository or local ``repo_path``."""
        args_tuple = tuple(str(arg) for arg in git_args)
        if not args_tuple:
            raise ConfigError("Git command arguments must not be empty.")

        normalized_target = target.strip().lower() if isinstance(target, str) else ""
        if normalized_target not in _VALID_GIT_TARGETS:
            raise ConfigError(
                f"Invalid git target {target!r}; expected one of {sorted(_VALID_GIT_TARGETS)}."
            )

        if not allow_destructive:
            destructive_reason = find_destructive_git_reason(args_tuple)
            if destructive_reason is not None:
                raise ConfigError(
                    f"Refusing potentially destructive git command ({destructive_reason}). "
                    "Pass --allow-destructive only when explicitly requested."
                )

        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._select_repo_options(self._resolve_options(options), repo)

        if normalized_target == "remote":
            use_remote = True
        elif normalized_target == "local":
            use_remote = False
        else:
            use_remote = opts.prefer_remote

        git_argv = ("git", *args_tuple)
        active_runner: CommandRunner = self.runner
        if dry_run and not isinstance(active_runner, DryRunRunner):
            active_runner = DryRunRunner(inner=active_runner)

        if use_remote:
            if not opts.remote_host or not opts.remote_repo_path:
                raise ConfigError(
                    "Remote git execution requires both 'source.git.options.remote_host' "
                    "and 'source.git.options.remote_repo_path'."
                )
            inner_override = active_runner if active_runner is not self.runner else None
            ssh = self._get_ssh_runner(opts, inner=inner_override)
            res = ssh.run(git_argv, cwd=opts.remote_repo_path, check=False)
            if res.returncode == 255:
                detail = res.stderr.strip() or f"SSH connection failed for {opts.remote_host}"
                raise ConnectivityError(detail)
            return GitCommandResult(
                command=res.argv or git_argv,
                args=args_tuple,
                target="remote",
                host=opts.remote_host,
                cwd=opts.remote_repo_path,
                remote=True,
                returncode=res.returncode,
                succeeded=res.returncode == 0,
                stdout=res.stdout,
                stderr=res.stderr,
                duration_seconds=res.duration_s,
            )

        repo_dir = self._resolve_repo_dir(root, opts)
        res = active_runner.run(git_argv, cwd=repo_dir, check=False)
        return GitCommandResult(
            command=res.argv or git_argv,
            args=args_tuple,
            target="local",
            host="",
            cwd=str(repo_dir),
            remote=False,
            returncode=res.returncode,
            succeeded=res.returncode == 0,
            stdout=res.stdout,
            stderr=res.stderr,
            duration_seconds=res.duration_s,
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
        if details.source_mode == "local" and details.dirty_count > 0:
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


__all__ = [
    "GitSourceAdapter",
    "GitSourceOptions",
    "GitSourceSnapshot",
    "find_destructive_git_reason",
]
