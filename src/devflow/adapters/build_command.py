"""Local command build adapter, shared template helpers, and build-log triage parser."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_str,
)
from devflow.domain.exceptions import ConfigError, ExecutionError
from devflow.domain.models import BuildResult, TriageFinding
from devflow.infra.runner import DryRunRunner, LocalRunner
from devflow.ports.runner import CommandRunner

_ALLOWED_COMMAND_BUILD_OPTIONS: frozenset[str] = frozenset(
    {
        "cwd",
        "default_profile",
        "clean_cmd_template",
        "build_cmd_template",
        "env_map",
        "artifact_template",
        "triage_log_path",
        "triage_patterns",
    }
)

_PATH_PLACEHOLDERS: frozenset[str] = frozenset({"profile"})
_PLACEHOLDER_RE = re.compile(r"(?P<pre> ?)\{(?P<key>[a-zA-Z0-9_]+)\}")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_DEFAULT_TRIAGE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^(?P<path>[^\s:][^:]*):(?P<line>\d+)(?::\d+)?:\s*"
            r"(?P<severity>fatal\s+error|error|warning|warn|note)\s*:\s*"
            r"(?P<message>.+)$",
            re.IGNORECASE,
        ),
        "info",
    ),
    (
        re.compile(
            r"^(?P<path>[^()\s][^()]*)\((?P<line>\d+)\)\s*:\s*"
            r"(?P<severity>fatal\s+error|error|warning|warn|note)\s*:\s*"
            r"(?P<message>.+)$",
            re.IGNORECASE,
        ),
        "info",
    ),
    (
        re.compile(
            r"^(?:\[(?P<bsev>FATAL|ERROR|WARN|WARNING)\]\s*|"
            r"(?P<severity>fatal\s+error|error|warning|warn)\s*:\s*)"
            r"(?P<message>.+)$",
            re.IGNORECASE,
        ),
        "info",
    ),
    (
        re.compile(r"^make(?:\[\d+\])?:\s+\*\*\*\s+(?P<message>.+)$"),
        "error",
    ),
)


@dataclass(frozen=True)
class TriageReport:
    """Structured triage findings paired with preserved raw output."""

    findings: tuple[TriageFinding, ...] = ()
    raw_output: str = ""
    command: tuple[str, ...] = ()
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize findings and raw triage output into a JSON-safe dictionary."""
        return {
            "source": self.source,
            "command": list(self.command),
            "findings": [item.to_dict() for item in self.findings],
            "raw_output": self.raw_output,
        }


def validate_env_map(raw_env_map: Any, *, context: str) -> Mapping[str, str]:
    """Validate an ``env_map`` option as a frozen mapping of ``str -> str``."""
    if raw_env_map is None:
        return MappingProxyType({})
    if not isinstance(raw_env_map, Mapping):
        raise ConfigError(f"Expected mapping for '{context}', got {type(raw_env_map).__name__}")
    clean: dict[str, str] = {}
    for k, v in raw_env_map.items():
        if not isinstance(k, str) or not k.strip():
            raise ConfigError(f"Keys in '{context}' must be non-empty strings.")
        if not isinstance(v, str):
            raise ConfigError(
                f"Values in '{context}' must be strings, got {type(v).__name__} for '{k}'."
            )
        clean[k] = v
    return MappingProxyType(clean)


def validate_triage_patterns(
    raw_patterns: Any,
    *,
    context: str,
) -> tuple[str, ...] | None:
    """Validate optional custom triage regex strings."""
    if raw_patterns is None:
        return None
    if isinstance(raw_patterns, (str, bytes)) or not isinstance(raw_patterns, Sequence):
        raise ConfigError(f"Expected list of regex strings for '{context}'.")
    validated: list[str] = []
    for idx, item in enumerate(raw_patterns):
        if not isinstance(item, str) or not item:
            raise ConfigError(f"Pattern at '{context}[{idx}]' must be a non-empty string.")
        try:
            re.compile(item)
        except re.error as exc:
            raise ConfigError(
                f"Invalid regex at '{context}[{idx}]' ({item!r}): {exc}"
            ) from exc
        validated.append(item)
    return tuple(validated)


def resolve_env_flag(env_name: str | None, env_map: Mapping[str, str]) -> str:
    """Resolve an environment flag from ``env_map`` or raise ``ConfigError``."""
    if env_name is None or not env_name.strip():
        return ""
    if env_name not in env_map:
        available = ", ".join(sorted(env_map.keys())) if env_map else "(none)"
        raise ConfigError(
            f"Unknown build env '{env_name}'. Configured env_map keys: {available}"
        )
    return env_map[env_name].strip()


def coerce_extra_args_tokens(
    extra_args: Sequence[str] | str | None,
) -> tuple[str, ...]:
    """Normalize ``extra_args`` from string or sequence into a tuple of CLI tokens."""
    if extra_args is None:
        return ()
    if isinstance(extra_args, str):
        stripped = extra_args.strip()
        if not stripped:
            return ()
        try:
            return tuple(shlex.split(stripped))
        except ValueError as exc:
            raise ConfigError(f"Invalid quoting in extra_args: {exc}") from exc
    if isinstance(extra_args, Sequence):
        return tuple(str(arg) for arg in extra_args if str(arg) != "")
    raise ConfigError(f"Expected sequence or string for extra_args, got {type(extra_args).__name__}")


def format_extra_args(extra_args: Sequence[str] | str | None) -> str:
    """Normalize and shell-quote user-supplied ``extra_args`` safely."""
    tokens = coerce_extra_args_tokens(extra_args)
    return shlex.join(tokens) if tokens else ""


def render_placeholders(
    template: str,
    replacements: Mapping[str, str],
) -> str:
    """Substitute ``{key}`` placeholders in one pass, collapsing empty optional spaces."""

    def _replace(match: re.Match[str]) -> str:
        key = match.group("key")
        pre = match.group("pre")
        if key not in replacements:
            raise ConfigError(f"Unknown template placeholder '{{{key}}}' in '{template}'.")
        val = replacements[key]
        if not val:
            return ""
        return f"{pre}{val}"

    return _PLACEHOLDER_RE.sub(_replace, template).strip()


def render_command_template(
    template: str,
    *,
    profile: str,
    env_flag: str = "",
    extra_args: Sequence[str] | str | None = None,
) -> str:
    """Substitute ``{profile}``, ``{env_flag}``, and ``{extra_args}`` in one pass."""
    replacements = {
        "profile": shlex.quote(profile),
        "env_flag": env_flag.strip(),
        "extra_args": format_extra_args(extra_args),
    }
    return render_placeholders(template, replacements)


def split_rendered_command(
    rendered: str,
    *,
    label: str = "command",
) -> tuple[str, ...]:
    """Split a rendered command string with ``shlex.split`` and ensure non-empty argv."""
    try:
        argv = tuple(shlex.split(rendered))
    except ValueError as exc:
        raise ConfigError(f"Invalid {label} syntax '{rendered}': {exc}") from exc
    if not argv:
        raise ConfigError(f"Rendered {label} must not be empty.")
    return argv


def render_path_template(template: str, *, profile: str) -> str:
    """Substitute ``{profile}`` into a filesystem path template in one pass."""
    if "\x00" in profile or ".." in Path(profile).parts:
        raise ConfigError(f"Unsafe profile name for artifact path template: {profile!r}")

    def _replace(match: re.Match[str]) -> str:
        key = match.group("key")
        pre = match.group("pre")
        if key not in _PATH_PLACEHOLDERS:
            raise ConfigError(
                f"Unknown path template placeholder '{{{key}}}' in '{template}'."
            )
        return f"{pre}{profile}"

    return _PLACEHOLDER_RE.sub(_replace, template).strip()


def _normalize_severity(raw: str) -> str:
    lowered = raw.strip().lower()
    if "fatal" in lowered or "error" in lowered:
        return "error"
    if "warn" in lowered:
        return "warning"
    return "info"


def _infer_severity(line: str) -> str:
    lowered = line.lower()
    if "fatal" in lowered or "error" in lowered or "fail" in lowered:
        return "error"
    if "warn" in lowered:
        return "warning"
    return "info"


def _finding_from_match(
    match: re.Match[str],
    *,
    source: str,
    clean_line: str,
    fallback_severity: str,
) -> TriageFinding:
    groups = match.groupdict()
    raw_sev = groups.get("severity") or groups.get("bsev") or ""
    severity = _normalize_severity(raw_sev) if raw_sev else fallback_severity
    raw_path = groups.get("path")
    path = raw_path.strip() if raw_path else None
    raw_line = groups.get("line")
    line_num = int(raw_line) if raw_line and raw_line.isdigit() else None
    title = (groups.get("message") or groups.get("title") or match.group(0)).strip()
    return TriageFinding(
        source=source,
        severity=severity,
        title=title,
        detail=clean_line,
        path=path,
        line=line_num,
    )


def parse_triage_output(
    text: str,
    *,
    source: str = "build",
    custom_patterns: Sequence[str] | None = None,
) -> tuple[TriageFinding, ...]:
    """Parse compiler and build diagnostics from ``text`` into ``TriageFinding`` items."""
    compiled_custom: list[re.Pattern[str]] = []
    if custom_patterns:
        for pat in custom_patterns:
            try:
                compiled_custom.append(re.compile(pat))
            except re.error as exc:
                raise ConfigError(f"Invalid triage regex {pat!r}: {exc}") from exc

    findings: list[TriageFinding] = []
    for raw_line in text.splitlines():
        clean_line = _ANSI_RE.sub("", raw_line).strip()
        if not clean_line:
            continue

        matched = False
        for custom_re in compiled_custom:
            custom_match = custom_re.search(clean_line)
            if custom_match is not None:
                findings.append(
                    _finding_from_match(
                        custom_match,
                        source=source,
                        clean_line=clean_line,
                        fallback_severity=_infer_severity(clean_line),
                    )
                )
                matched = True
                break
        if matched:
            continue

        for rule_re, default_sev in _DEFAULT_TRIAGE_RULES:
            rule_match = rule_re.search(clean_line)
            if rule_match is not None:
                findings.append(
                    _finding_from_match(
                        rule_match,
                        source=source,
                        clean_line=clean_line,
                        fallback_severity=default_sev,
                    )
                )
                break

    return tuple(findings)


def resolve_build_profile(
    profile: str | None,
    target: str | None,
    default_profile: str,
) -> str:
    """Resolve effective build profile from explicit ``profile``, ``target``, or default."""
    effective = (
        profile
        if profile is not None
        else (target if target is not None else default_profile)
    )
    if not effective.strip():
        raise ConfigError("Build profile must not be empty.")
    return effective


def select_build_runner(
    runner: CommandRunner,
    *,
    dry_run: bool,
) -> tuple[CommandRunner, bool]:
    """Return ``(effective_runner, is_dry_run)`` wrapping with ``DryRunRunner`` if needed."""
    is_dry = dry_run or isinstance(runner, DryRunRunner)
    if dry_run and not isinstance(runner, DryRunRunner):
        return DryRunRunner(inner=runner), True
    return runner, is_dry


def resolve_project_path(project_root: Path, raw_path: str) -> Path:
    """Resolve ``raw_path`` relative to ``project_root`` unless already absolute."""
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return (project_root / path).resolve()


def verify_local_artifact(artifact_path: Path) -> None:
    """Verify ``artifact_path`` exists as a non-empty regular file."""
    if not artifact_path.is_file():
        raise ExecutionError(f"Expected build artifact not found: {artifact_path}")
    if artifact_path.stat().st_size <= 0:
        raise ExecutionError(f"Build artifact is empty (0 bytes): {artifact_path}")


@dataclass(frozen=True)
class CommandBuildOptions:
    """Validated options for ``CommandBuildAdapter``."""

    cwd: str = "."
    default_profile: str = "default"
    clean_cmd_template: str = ""
    build_cmd_template: str = ""
    env_map: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    artifact_template: str = ""
    triage_log_path: str = ""
    triage_patterns: tuple[str, ...] | None = None


class CommandBuildAdapter:
    """``BuildAdapter`` executing local shell build commands and log triage."""

    name: str = "command"

    def __init__(
        self,
        options: Mapping[str, Any] | CommandBuildOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
    ) -> None:
        if isinstance(options, CommandBuildOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = CommandBuildOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._project_root = Path(project_root) if project_root is not None else Path(".")

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> CommandBuildOptions:
        """Strictly validate ``build.command`` options into ``CommandBuildOptions``."""
        data = ensure_options_mapping(raw_options, context="build.command.options")
        reject_unknown_keys(
            data, _ALLOWED_COMMAND_BUILD_OPTIONS, context="build.command.options"
        )

        cwd = require_str(
            data.get("cwd", "."),
            field="build.command.options.cwd",
            allow_empty=False,
        )
        default_profile = require_str(
            data.get("default_profile", "default"),
            field="build.command.options.default_profile",
            allow_empty=False,
        )
        clean_cmd_template = require_str(
            data.get("clean_cmd_template", ""),
            field="build.command.options.clean_cmd_template",
            allow_empty=True,
        )
        build_cmd_template = require_str(
            data.get("build_cmd_template", ""),
            field="build.command.options.build_cmd_template",
            allow_empty=True,
        )
        env_map = validate_env_map(
            data.get("env_map", {}),
            context="build.command.options.env_map",
        )
        artifact_template = require_str(
            data.get("artifact_template", ""),
            field="build.command.options.artifact_template",
            allow_empty=True,
        )
        triage_log_path = require_str(
            data.get("triage_log_path", ""),
            field="build.command.options.triage_log_path",
            allow_empty=True,
        )
        triage_patterns = validate_triage_patterns(
            data.get("triage_patterns"),
            context="build.command.options.triage_patterns",
        )

        return CommandBuildOptions(
            cwd=cwd,
            default_profile=default_profile,
            clean_cmd_template=clean_cmd_template,
            build_cmd_template=build_cmd_template,
            env_map=env_map,
            artifact_template=artifact_template,
            triage_log_path=triage_log_path,
            triage_patterns=triage_patterns,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | CommandBuildOptions | None
    ) -> CommandBuildOptions:
        if options is None:
            return self.options
        if isinstance(options, CommandBuildOptions):
            return options
        return self.validate_options(options)

    def _split_command(self, rendered: str) -> tuple[str, ...]:
        try:
            argv = tuple(shlex.split(rendered))
        except ValueError as exc:
            raise ConfigError(f"Invalid command syntax '{rendered}': {exc}") from exc
        if not argv:
            raise ConfigError("Rendered build command must not be empty.")
        return argv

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
        """Execute optional clean and local build commands and verify artifact."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        effective_profile = resolve_build_profile(
            profile, target, opts.default_profile
        )
        if not opts.build_cmd_template.strip():
            raise ConfigError(
                "build_cmd_template must be configured for CommandBuildAdapter."
            )

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)

        work_dir = resolve_project_path(root, opts.cwd)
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
            clean_argv = self._split_command(clean_cmd)
            clean_res = active_runner.run(clean_argv, cwd=work_dir, check=True)
            total_duration += clean_res.duration_s

        build_cmd = render_command_template(
            opts.build_cmd_template,
            profile=effective_profile,
            env_flag=env_flag,
            extra_args=extra_args,
        )
        build_argv = self._split_command(build_cmd)
        build_res = active_runner.run(build_argv, cwd=work_dir, check=True)
        total_duration += build_res.duration_s

        artifacts: tuple[str, ...] = ()
        if opts.artifact_template.strip():
            rendered_art = render_path_template(
                opts.artifact_template,
                profile=effective_profile,
            )
            art_path = resolve_project_path(root, rendered_art)
            if not is_dry:
                verify_local_artifact(art_path)
            artifacts = (str(art_path),)

        summary = (
            f"Dry-run build command for profile '{effective_profile}'"
            if is_dry
            else f"Built profile '{effective_profile}'"
        )
        log_path = (
            str(resolve_project_path(root, opts.triage_log_path))
            if opts.triage_log_path.strip()
            else None
        )
        return BuildResult(
            target=effective_profile,
            succeeded=True,
            duration_seconds=total_duration,
            artifacts=artifacts,
            command=build_argv,
            summary=summary,
            log_path=log_path,
        )

    def triage_report(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        log_text: str | None = None,
    ) -> TriageReport:
        """Parse build log text or ``triage_log_path`` into a ``TriageReport``."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        if log_text is not None:
            raw_text = log_text
        elif opts.triage_log_path.strip():
            log_file = resolve_project_path(root, opts.triage_log_path)
            if not log_file.is_file():
                raise ExecutionError(f"Triage log file not found: {log_file}")
            raw_text = log_file.read_text(encoding="utf-8", errors="replace")
        else:
            raw_text = ""

        findings = parse_triage_output(
            raw_text,
            source=self.name,
            custom_patterns=opts.triage_patterns,
        )
        return TriageReport(
            findings=findings,
            raw_output=raw_text,
            command=(),
            source=self.name,
        )

    def triage(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        log_text: str | None = None,
    ) -> tuple[TriageFinding, ...]:
        """Parse build log text or ``triage_log_path`` into ``TriageFinding`` items."""
        return self.triage_report(
            project_root,
            options,
            log_text=log_text,
        ).findings


__all__ = [
    "CommandBuildAdapter",
    "CommandBuildOptions",
    "TriageReport",
    "coerce_extra_args_tokens",
    "format_extra_args",
    "parse_triage_output",
    "render_command_template",
    "render_path_template",
    "render_placeholders",
    "resolve_build_profile",
    "resolve_env_flag",
    "resolve_project_path",
    "select_build_runner",
    "split_rendered_command",
    "validate_env_map",
    "validate_triage_patterns",
    "verify_local_artifact",
]
