"""Remote SSH build adapter with local_mount/scp artifact handling and triage."""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from devflow.adapters.build_command import (
    TriageReport,
    format_extra_args,
    parse_triage_output,
    render_command_template,
    render_path_template,
    resolve_build_profile,
    resolve_env_flag,
    resolve_project_path,
    select_build_runner,
    validate_env_map,
    validate_triage_patterns,
    verify_local_artifact,
)
from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_port,
    require_str,
)
from devflow.domain.exceptions import CommandError, ConfigError, ConnectivityError
from devflow.domain.models import BuildResult, TriageFinding
from devflow.infra.runner import DryRunRunner, LocalRunner, SshRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_REMOTE_SSH_OPTIONS: frozenset[str] = frozenset(
    {
        "host",
        "port",
        "user",
        "key_path",
        "remote_source_dir",
        "env_bootstrap",
        "extra_path",
        "default_profile",
        "clean_cmd_template",
        "build_cmd_template",
        "env_map",
        "triage_cmd",
        "local_artifact_template",
        "fetch_mode",
        "remote_artifact_template",
        "local_artifact_dir",
        "triage_patterns",
    }
)

_VALID_FETCH_MODES: frozenset[str] = frozenset({"local_mount", "scp"})


@dataclass(frozen=True)
class RemoteSshBuildOptions:
    """Validated options for ``RemoteSshBuildAdapter``."""

    host: str = ""
    port: int = 22
    user: str = ""
    key_path: str = ""
    remote_source_dir: str = ""
    env_bootstrap: str = ""
    extra_path: str = ""
    default_profile: str = "default"
    clean_cmd_template: str = ""
    build_cmd_template: str = ""
    env_map: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    triage_cmd: str = ""
    local_artifact_template: str = ""
    fetch_mode: str = "local_mount"
    remote_artifact_template: str = ""
    local_artifact_dir: str = ""
    triage_patterns: tuple[str, ...] | None = None


class RemoteSshBuildAdapter:
    """``BuildAdapter`` running remote SSH clean/build/triage and fetching artifacts."""

    name: str = "remote_ssh"

    def __init__(
        self,
        options: Mapping[str, Any] | RemoteSshBuildOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        ssh_runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, RemoteSshBuildOptions):
            self.options: RemoteSshBuildOptions | None = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = None

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._ssh_runner = ssh_runner
        self._project_root = Path(project_root) if project_root is not None else Path(".")

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> RemoteSshBuildOptions:
        """Strictly validate ``build.remote_ssh`` options matching Spec Section 5.4."""
        data = ensure_options_mapping(raw_options, context="build.remote_ssh.options")
        reject_unknown_keys(
            data, _ALLOWED_REMOTE_SSH_OPTIONS, context="build.remote_ssh.options"
        )

        for required_key in ("host", "user", "remote_source_dir"):
            if required_key not in data:
                raise ConfigError(
                    f"Missing required option '{required_key}' in build.remote_ssh.options."
                )

        host = require_str(
            data["host"],
            field="build.remote_ssh.options.host",
            allow_empty=False,
            allow_whitespace=False,
        )
        port = require_port(
            data.get("port", 22),
            field="build.remote_ssh.options.port",
        )
        user = require_str(
            data["user"],
            field="build.remote_ssh.options.user",
            allow_empty=False,
            allow_whitespace=False,
        )
        key_path = require_str(
            data.get("key_path", ""),
            field="build.remote_ssh.options.key_path",
            allow_empty=True,
        )
        remote_source_dir = require_str(
            data["remote_source_dir"],
            field="build.remote_ssh.options.remote_source_dir",
            allow_empty=False,
        )
        env_bootstrap = require_str(
            data.get("env_bootstrap", ""),
            field="build.remote_ssh.options.env_bootstrap",
            allow_empty=True,
        )
        extra_path = require_str(
            data.get("extra_path", ""),
            field="build.remote_ssh.options.extra_path",
            allow_empty=True,
        )
        default_profile = require_str(
            data.get("default_profile", "default"),
            field="build.remote_ssh.options.default_profile",
            allow_empty=False,
        )
        clean_cmd_template = require_str(
            data.get("clean_cmd_template", ""),
            field="build.remote_ssh.options.clean_cmd_template",
            allow_empty=True,
        )
        build_cmd_template = require_str(
            data.get("build_cmd_template", ""),
            field="build.remote_ssh.options.build_cmd_template",
            allow_empty=True,
        )
        env_map = validate_env_map(
            data.get("env_map", {}),
            context="build.remote_ssh.options.env_map",
        )
        triage_cmd = require_str(
            data.get("triage_cmd", ""),
            field="build.remote_ssh.options.triage_cmd",
            allow_empty=True,
        )
        local_artifact_template = require_str(
            data.get("local_artifact_template", ""),
            field="build.remote_ssh.options.local_artifact_template",
            allow_empty=True,
        )
        fetch_mode = require_str(
            data.get("fetch_mode", "local_mount"),
            field="build.remote_ssh.options.fetch_mode",
            allow_empty=False,
        )
        if fetch_mode not in _VALID_FETCH_MODES:
            raise ConfigError(
                f"Invalid fetch_mode {fetch_mode!r}; expected one of {sorted(_VALID_FETCH_MODES)}."
            )

        remote_artifact_template = require_str(
            data.get("remote_artifact_template", ""),
            field="build.remote_ssh.options.remote_artifact_template",
            allow_empty=True,
        )
        local_artifact_dir = require_str(
            data.get("local_artifact_dir", ""),
            field="build.remote_ssh.options.local_artifact_dir",
            allow_empty=True,
        )
        triage_patterns = validate_triage_patterns(
            data.get("triage_patterns"),
            context="build.remote_ssh.options.triage_patterns",
        )

        return RemoteSshBuildOptions(
            host=host,
            port=port,
            user=user,
            key_path=key_path,
            remote_source_dir=remote_source_dir,
            env_bootstrap=env_bootstrap,
            extra_path=extra_path,
            default_profile=default_profile,
            clean_cmd_template=clean_cmd_template,
            build_cmd_template=build_cmd_template,
            env_map=env_map,
            triage_cmd=triage_cmd,
            local_artifact_template=local_artifact_template,
            fetch_mode=fetch_mode,
            remote_artifact_template=remote_artifact_template,
            local_artifact_dir=local_artifact_dir,
            triage_patterns=triage_patterns,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | RemoteSshBuildOptions | None
    ) -> RemoteSshBuildOptions:
        if options is not None:
            if isinstance(options, RemoteSshBuildOptions):
                return options
            return self.validate_options(options)
        if self.options is not None:
            return self.options
        raise ConfigError("RemoteSshBuildAdapter requires configured options.")

    def _get_ssh_runner(
        self,
        opts: RemoteSshBuildOptions,
        inner_runner: CommandRunner,
    ) -> CommandRunner:
        if self._ssh_runner is not None:
            return self._ssh_runner
        return SshRunner(
            opts.host,
            user=opts.user,
            port=opts.port,
            identity_file=opts.key_path or None,
            inner=inner_runner,
        )

    def _wrap_remote_shell_argv(
        self,
        opts: RemoteSshBuildOptions,
        cmd: str,
    ) -> tuple[str, ...]:
        parts: list[str] = []
        if opts.extra_path.strip():
            parts.append(f"export PATH={shlex.quote(opts.extra_path.strip())}:$PATH")
        if opts.env_bootstrap.strip():
            parts.append(opts.env_bootstrap.strip())
        parts.append(cmd)
        script = " && ".join(parts)
        shell_bin = "bash" if "source " in opts.env_bootstrap else "sh"
        return (shell_bin, "-c", script)

    def _resolve_scp_destination(
        self,
        root: Path,
        opts: RemoteSshBuildOptions,
        remote_artifact_path: str,
        *,
        profile: str,
    ) -> Path:
        filename = Path(remote_artifact_path).name
        if opts.local_artifact_dir.strip():
            dest_dir = resolve_project_path(root, opts.local_artifact_dir)
            return dest_dir / filename
        if opts.local_artifact_template.strip():
            # Fallback when caller sets local_artifact_template instead of local_artifact_dir
            rendered_local = render_path_template(
                opts.local_artifact_template,
                profile=profile,
            )
            return resolve_project_path(root, rendered_local)
        return root / filename

    def build(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        target: str | None = None,
        dry_run: bool = False,
        profile: str | None = None,
        clean: bool = False,
        env_name: str | None = None,
        extra_args: Sequence[str] | str | None = None,
    ) -> BuildResult:
        """Run optional clean + build over SSH and verify/fetch the build artifact."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        effective_profile = resolve_build_profile(
            profile, target, opts.default_profile
        )
        if not opts.build_cmd_template.strip():
            raise ConfigError(
                "build_cmd_template must be configured for RemoteSshBuildAdapter."
            )

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)
        ssh = self._get_ssh_runner(opts, active_runner)
        env_flag = resolve_env_flag(env_name, opts.env_map)
        total_duration = 0.0

        if clean:
            if not opts.clean_cmd_template.strip():
                raise ConfigError(
                    "clean=True requested, but clean_cmd_template is not configured."
                )
            clean_cmd = render_command_template(
                opts.clean_cmd_template,
                profile=effective_profile,
                env_flag=env_flag,
                extra_args=extra_args,
            )
            clean_argv = self._wrap_remote_shell_argv(opts, clean_cmd)
            clean_res = ssh.run(clean_argv, cwd=opts.remote_source_dir, check=True)
            total_duration += clean_res.duration_s

        build_cmd = render_command_template(
            opts.build_cmd_template,
            profile=effective_profile,
            env_flag=env_flag,
            extra_args=extra_args,
        )
        formatted_extra = format_extra_args(extra_args)
        if "{extra_args}" not in opts.build_cmd_template and formatted_extra:
            build_cmd = f"{build_cmd} {formatted_extra}"
        build_argv = self._wrap_remote_shell_argv(opts, build_cmd)
        build_res = ssh.run(build_argv, cwd=opts.remote_source_dir, check=True)
        total_duration += build_res.duration_s

        artifacts: tuple[str, ...] = ()
        if opts.fetch_mode == "scp":
            if not opts.remote_artifact_template.strip():
                raise ConfigError(
                    "remote_artifact_template is required when fetch_mode is 'scp'."
                )
            remote_art = render_path_template(
                opts.remote_artifact_template,
                profile=effective_profile,
            )
            local_dest = self._resolve_scp_destination(
                root, opts, remote_art, profile=effective_profile
            )
            if not is_dry:
                local_dest.parent.mkdir(parents=True, exist_ok=True)
            scp_argv: list[str] = [
                "scp",
                "-o",
                "BatchMode=yes",
                "-P",
                str(opts.port),
            ]
            if opts.key_path.strip():
                scp_argv.extend(["-i", opts.key_path.strip()])
            scp_argv.extend([f"{opts.user}@{opts.host}:{remote_art}", str(local_dest)])
            try:
                scp_res = active_runner.run(scp_argv, check=True)
            except CommandError as exc:
                if exc.returncode == 255:
                    detail = exc.stderr.strip() or str(exc)
                    raise ConnectivityError(detail) from exc
                raise
            total_duration += scp_res.duration_s
            if not is_dry:
                verify_local_artifact(local_dest)
            artifacts = (str(local_dest),)
        elif opts.local_artifact_template.strip():
            rendered_local = render_path_template(
                opts.local_artifact_template,
                profile=effective_profile,
            )
            local_path = resolve_project_path(root, rendered_local)
            if not is_dry:
                verify_local_artifact(local_path)
            artifacts = (str(local_path),)

        summary = (
            f"Dry-run remote SSH build for profile '{effective_profile}'"
            if is_dry
            else f"Remote SSH build succeeded for profile '{effective_profile}'"
        )
        return BuildResult(
            target=effective_profile,
            succeeded=True,
            duration_seconds=total_duration,
            artifacts=artifacts,
            command=build_argv,
            summary=summary,
            log_path=None,
        )

    def triage_report(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        log_text: str | None = None,
        dry_run: bool = False,
    ) -> TriageReport:
        """Execute remote ``triage_cmd`` over SSH and parse findings while keeping raw output."""
        del project_root
        opts = self._resolve_options(options)

        if log_text is not None:
            findings = parse_triage_output(
                log_text,
                source=self.name,
                custom_patterns=opts.triage_patterns,
            )
            return TriageReport(
                findings=findings,
                raw_output=log_text,
                command=(),
                source=self.name,
            )

        if not opts.triage_cmd.strip():
            raise ConfigError(
                "triage_cmd must be configured for RemoteSshBuildAdapter.triage_report()."
            )

        active_runner, _ = select_build_runner(self.runner, dry_run=dry_run)
        ssh = self._get_ssh_runner(opts, active_runner)
        triage_argv = self._wrap_remote_shell_argv(opts, opts.triage_cmd.strip())

        try:
            res = ssh.run(triage_argv, cwd=opts.remote_source_dir, check=True)
            stdout, stderr = res.stdout, res.stderr
        except CommandError as exc:
            # Triage commands often exit non-zero when build errors exist in logs.
            stdout, stderr = exc.stdout, exc.stderr

        combined_parts = [part for part in (stdout.rstrip("\n"), stderr.rstrip("\n")) if part]
        raw_output = ("\n".join(combined_parts) + "\n") if combined_parts else ""
        findings = parse_triage_output(
            raw_output,
            source=self.name,
            custom_patterns=opts.triage_patterns,
        )
        return TriageReport(
            findings=findings,
            raw_output=raw_output,
            command=triage_argv,
            source=self.name,
        )

    def triage(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        log_text: str | None = None,
        dry_run: bool = False,
    ) -> tuple[TriageFinding, ...]:
        """Execute remote ``triage_cmd`` (or parse ``log_text``) into ``TriageFinding`` items."""
        return self.triage_report(
            project_root,
            options,
            log_text=log_text,
            dry_run=dry_run,
        ).findings


__all__ = ["RemoteSshBuildAdapter", "RemoteSshBuildOptions"]
