"""Local command deploy adapter supporting ``{image}`` and ``extra_args``."""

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
    require_str_tuple,
)
from devflow.domain.exceptions import ConfigError
from devflow.domain.models import DeployResult, EnvOptionValue
from devflow.infra.runner import LocalRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_COMMAND_DEPLOY_OPTIONS: frozenset[str] = frozenset(
    {"cwd", "cmd_template", "extra_args"}
)


@dataclass(frozen=True)
class CommandDeployOptions:
    """Validated options for ``CommandDeployAdapter``."""

    cwd: str = "."
    cmd_template: str = ""
    extra_args: tuple[str, ...] = ()


class CommandDeployAdapter:
    """``DeployAdapter`` executing a templated local deployment command."""

    name: str = "command"

    def __init__(
        self,
        options: Mapping[str, Any] | CommandDeployOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, CommandDeployOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = CommandDeployOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._project_root = Path(project_root) if project_root is not None else Path(".")

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> CommandDeployOptions:
        """Strictly validate ``deploy.command`` options into ``CommandDeployOptions``."""
        data = ensure_options_mapping(raw_options, context="deploy.command.options")
        reject_unknown_keys(
            data, _ALLOWED_COMMAND_DEPLOY_OPTIONS, context="deploy.command.options"
        )

        cwd = require_str(
            data.get("cwd", "."),
            field="deploy.command.options.cwd",
            allow_empty=False,
        )
        cmd_template = require_str(
            data.get("cmd_template", ""),
            field="deploy.command.options.cmd_template",
            allow_empty=True,
        )
        raw_extra = data.get("extra_args", ())
        if isinstance(raw_extra, EnvOptionValue) and raw_extra.strip().startswith("["):
            extra_args = require_str_tuple(
                raw_extra, field="deploy.command.options.extra_args"
            )
        else:
            if isinstance(raw_extra, (bytes, bool, int, float)):
                raise ConfigError(
                    f"Expected list or string for 'deploy.command.options.extra_args', "
                    f"got {type(raw_extra).__name__}"
                )
            if isinstance(raw_extra, Sequence) and not isinstance(raw_extra, str):
                for idx, item in enumerate(raw_extra):
                    if not isinstance(item, str):
                        raise ConfigError(
                            f"Expected string at 'deploy.command.options.extra_args[{idx}]', "
                            f"got {type(item).__name__}"
                        )
            extra_args = coerce_extra_args_tokens(raw_extra)

        return CommandDeployOptions(
            cwd=cwd,
            cmd_template=cmd_template,
            extra_args=extra_args,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | CommandDeployOptions | None
    ) -> CommandDeployOptions:
        if options is None:
            return self.options
        if isinstance(options, CommandDeployOptions):
            return options
        return self.validate_options(options)

    def deploy(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        target: str | None = None,
        dry_run: bool = False,
        image: str | Path | None = None,
        extra_args: Sequence[str] | str | None = None,
    ) -> DeployResult:
        """Render ``cmd_template`` and execute local deployment command."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        if not opts.cmd_template.strip():
            raise ConfigError(
                "cmd_template must be configured for CommandDeployAdapter."
            )

        effective_image = (
            str(image)
            if image is not None
            else (str(target) if target is not None else "")
        )
        effective_target = (
            str(target)
            if target is not None and str(target).strip()
            else (Path(effective_image).name if effective_image.strip() else "command")
        )

        if "{image}" in opts.cmd_template and not effective_image.strip():
            raise ConfigError(
                "CommandDeployAdapter requires an image or target path for '{image}' placeholder."
            )
        if "{target}" in opts.cmd_template and not effective_target.strip():
            raise ConfigError(
                "CommandDeployAdapter requires a target value for '{target}' placeholder."
            )

        combined_extra = opts.extra_args + coerce_extra_args_tokens(extra_args)
        rendered = render_placeholders(
            opts.cmd_template,
            {
                "image": shlex.quote(effective_image) if effective_image else "",
                "target": shlex.quote(effective_target),
                "extra_args": format_extra_args(combined_extra),
            },
        )
        argv = split_rendered_command(rendered, label="deploy command")
        if "{extra_args}" not in opts.cmd_template and combined_extra:
            argv = argv + combined_extra

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)
        work_dir = resolve_project_path(root, opts.cwd)
        res = active_runner.run(argv, cwd=work_dir, check=True)

        deployed = (effective_image,) if effective_image.strip() else ()
        summary = (
            f"Dry-run deploy command for '{effective_target}'"
            if is_dry
            else f"Deployed '{effective_target}' via command"
        )
        return DeployResult(
            target=effective_target,
            host="local",
            succeeded=True,
            duration_seconds=res.duration_s,
            deployed_paths=deployed,
            summary=summary,
            log_path=None,
        )


__all__ = ["CommandDeployAdapter", "CommandDeployOptions"]
