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
    require_str,
)
from devflow.domain.exceptions import CommandError, ConfigError
from devflow.domain.models import VerifyResult
from devflow.infra.runner import LocalRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_COMMAND_VERIFY_OPTIONS: frozenset[str] = frozenset(
    {"cwd", "cmd_template", "probe_cmd", "stats_cmd"}
)


@dataclass(frozen=True)
class CommandVerifyOptions:
    """Validated options for ``CommandVerifyAdapter``."""

    cwd: str = "."
    cmd_template: str = ""
    probe_cmd: str = ""
    stats_cmd: str = ""


class CommandVerifyAdapter:
    """``VerifyAdapter`` executing configured verification, probe, or stats commands."""

    name: str = "command"

    def __init__(
        self,
        options: Mapping[str, Any] | CommandVerifyOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, CommandVerifyOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = CommandVerifyOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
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

        return CommandVerifyOptions(
            cwd=cwd,
            cmd_template=cmd_template,
            probe_cmd=probe_cmd,
            stats_cmd=stats_cmd,
        )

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

        work_dir = resolve_project_path(root, opts.cwd)

        try:
            res = active_runner.run(argv, cwd=work_dir, check=True)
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
