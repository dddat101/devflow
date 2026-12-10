"""Generic command verification adapter supporting default, probe, and stats modes."""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.adapters.build_command import (
    coerce_extra_args_tokens,
    format_extra_args,
    render_placeholders,
    resolve_project_path,
    select_build_runner,
    split_rendered_command,
)
from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_port,
    require_str,
)
from devflow.domain.exceptions import CommandError, ConfigError
from devflow.domain.models import VerifyResult
from devflow.infra.runner import LocalRunner, SshRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_COMMAND_VERIFY_OPTIONS: frozenset[str] = frozenset(
    {
        "cwd",
        "cmd_template",
        "probe_cmd",
        "stats_cmd",
        "remote_host",
        "remote_port",
        "remote_user",
        "remote_key_path",
        "remote_cwd",
        "env_bootstrap",
        "extra_path",
    }
)


@dataclass(frozen=True)
class CommandVerifyOptions:
    """Validated options for ``CommandVerifyAdapter``."""

    cwd: str = "."
    cmd_template: str = ""
    probe_cmd: str = ""
    stats_cmd: str = ""
    remote_host: str = ""
    remote_port: int = 22
    remote_user: str = ""
    remote_key_path: str = ""
    remote_cwd: str = ""
    env_bootstrap: str = ""
    extra_path: str = ""


class CommandVerifyAdapter:
    """``VerifyAdapter`` executing configured verification, probe, or stats commands."""

    name: str = "command"

    def __init__(
        self,
        options: Mapping[str, Any] | CommandVerifyOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        ssh_runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, CommandVerifyOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = CommandVerifyOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._ssh_runner = ssh_runner
        self._project_root = Path(project_root) if project_root is not None else Path(".")

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> CommandVerifyOptions:
        """Strictly validate ``verify.command`` options into ``CommandVerifyOptions``."""
        data = ensure_options_mapping(raw_options, context="verify.command.options")
        reject_unknown_keys(
            data, _ALLOWED_COMMAND_VERIFY_OPTIONS, context="verify.command.options"
        )

        cwd = require_str(
            data.get("cwd", "."),
            field="verify.command.options.cwd",
            allow_empty=False,
        )
        cmd_template = require_str(
            data.get("cmd_template", ""),
            field="verify.command.options.cmd_template",
            allow_empty=True,
        )
        probe_cmd = require_str(
            data.get("probe_cmd", ""),
            field="verify.command.options.probe_cmd",
            allow_empty=True,
        )
        stats_cmd = require_str(
            data.get("stats_cmd", ""),
            field="verify.command.options.stats_cmd",
            allow_empty=True,
        )
        remote_host = require_str(
            data.get("remote_host", ""),
            field="verify.command.options.remote_host",
            allow_empty=True,
            allow_whitespace=False,
        )
        remote_port = require_port(
            data.get("remote_port", 22),
            field="verify.command.options.remote_port",
        )
        remote_user = require_str(
            data.get("remote_user", ""),
            field="verify.command.options.remote_user",
            allow_empty=True,
            allow_whitespace=False,
        )
        remote_key_path = require_str(
            data.get("remote_key_path", ""),
            field="verify.command.options.remote_key_path",
            allow_empty=True,
        )
        remote_cwd = require_str(
            data.get("remote_cwd", ""),
            field="verify.command.options.remote_cwd",
            allow_empty=True,
        )
        env_bootstrap = require_str(
            data.get("env_bootstrap", ""),
            field="verify.command.options.env_bootstrap",
            allow_empty=True,
        )
        extra_path = require_str(
            data.get("extra_path", ""),
            field="verify.command.options.extra_path",
            allow_empty=True,
        )

        return CommandVerifyOptions(
            cwd=cwd,
            cmd_template=cmd_template,
            probe_cmd=probe_cmd,
            stats_cmd=stats_cmd,
            remote_host=remote_host,
            remote_port=remote_port,
            remote_user=remote_user,
            remote_key_path=remote_key_path,
            remote_cwd=remote_cwd,
            env_bootstrap=env_bootstrap,
            extra_path=extra_path,
        )

    def _get_ssh_runner(
        self,
        opts: CommandVerifyOptions,
        inner_runner: CommandRunner,
    ) -> CommandRunner:
        if self._ssh_runner is not None and inner_runner is self.runner:
            return self._ssh_runner
        return SshRunner(
            opts.remote_host,
            user=opts.remote_user or None,
            port=opts.remote_port,
            identity_file=opts.remote_key_path or None,
            inner=inner_runner,
        )

    @staticmethod
    def _wrap_remote_shell_argv(
        opts: CommandVerifyOptions,
        argv: tuple[str, ...],
    ) -> tuple[str, ...]:
        if not opts.extra_path.strip() and not opts.env_bootstrap.strip():
            return argv
        parts: list[str] = []
        if opts.extra_path.strip():
            parts.append(f"export PATH={shlex.quote(opts.extra_path.strip())}:$PATH")
        if opts.env_bootstrap.strip():
            parts.append(opts.env_bootstrap.strip())
        parts.append(shlex.join(argv))
        shell_bin = "bash" if "source " in opts.env_bootstrap else "sh"
        return (shell_bin, "-c", " && ".join(parts))

    def _resolve_options(
        self, options: Mapping[str, Any] | CommandVerifyOptions | None
    ) -> CommandVerifyOptions:
        if options is None:
            return self.options
        if isinstance(options, CommandVerifyOptions):
            return options
        return self.validate_options(options)

    def verify(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        suite: str = "",
        dry_run: bool = False,
        probe: bool = False,
        stats: bool = False,
        scenario: str = "",
        extra_args: Sequence[str] | str | None = None,
        evidence_dir: Path | None = None,
    ) -> VerifyResult:
        """Execute verification command (or ``probe_cmd`` / ``stats_cmd``) and return ``VerifyResult``."""
        if probe and stats:
            raise ConfigError("Cannot specify both probe=True and stats=True.")
        if (probe or stats) and scenario.strip():
            raise ConfigError("Cannot specify scenario with probe=True or stats=True.")

        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        if probe:
            mode_label = "probe"
            template = opts.probe_cmd
            missing_msg = "probe_cmd must be configured for CommandVerifyAdapter probe mode."
        elif stats:
            mode_label = "stats"
            template = opts.stats_cmd
            missing_msg = "stats_cmd must be configured for CommandVerifyAdapter stats mode."
        else:
            mode_label = "verify"
            template = opts.cmd_template
            missing_msg = "cmd_template must be configured for CommandVerifyAdapter."

        if not template.strip():
            raise ConfigError(missing_msg)

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)
        effective_ev_dir = (
            evidence_dir
            if evidence_dir is not None
            else (Path("<evidence_dir>") if is_dry else None)
        )
        if "{evidence_dir}" in template and effective_ev_dir is None:
            raise ConfigError(
                f"Template '{template}' references '{{evidence_dir}}', but no evidence_dir was provided."
            )

        effective_suite = suite.strip() or ("command" if mode_label == "verify" else f"command:{mode_label}")
        extra_tokens = coerce_extra_args_tokens(extra_args)
        rendered = render_placeholders(
            template,
            {
                "suite": shlex.quote(effective_suite),
                "scenario": shlex.quote(scenario.strip()) if scenario.strip() else "",
                "extra_args": format_extra_args(extra_tokens),
                "evidence_dir": shlex.quote(str(effective_ev_dir)) if effective_ev_dir is not None else "",
            },
        )
        argv = split_rendered_command(rendered, label=f"{mode_label} command")
        if "{extra_args}" not in template and extra_tokens:
            argv = argv + extra_tokens

        if opts.remote_host:
            exec_runner = self._get_ssh_runner(opts, active_runner)
            exec_argv = self._wrap_remote_shell_argv(opts, argv)
            exec_cwd: str | Path = opts.remote_cwd.strip() or opts.cwd
        else:
            exec_runner = active_runner
            exec_argv = argv
            exec_cwd = resolve_project_path(root, opts.cwd)

        try:
            res = exec_runner.run(exec_argv, cwd=exec_cwd, check=True)
        except CommandError as exc:
            detail = exc.stderr.strip() or exc.stdout.strip() or str(exc)
            return VerifyResult(
                suite=effective_suite,
                passed=False,
                total=1,
                failed=1,
                skipped=0,
                duration_seconds=0.0,
                summary=f"{mode_label} command failed (exit {exc.returncode})",
                report_path=None,
                failures=(detail,),
            )

        summary = (
            f"Dry-run {mode_label} command for suite '{effective_suite}'"
            if is_dry
            else f"{mode_label} command passed for suite '{effective_suite}'"
        )
        return VerifyResult(
            suite=effective_suite,
            passed=True,
            total=0 if is_dry else 1,
            failed=0,
            skipped=0,
            duration_seconds=res.duration_s,
            summary=summary,
            report_path=None,
            failures=(),
        )


__all__ = ["CommandVerifyAdapter", "CommandVerifyOptions"]
