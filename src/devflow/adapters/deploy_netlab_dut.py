"""Netlab DUT firmware upgrade deploy adapter and shared netlab CLI/sudo helpers."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.adapters.build_command import resolve_project_path, select_build_runner
from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_bool,
    require_choice,
    require_port,
    require_positive_float,
    require_str,
)
from devflow.domain.exceptions import (
    CommandError,
    ConfigError,
    ConnectivityError,
    ExecutionError,
    PrivilegeError,
)
from devflow.domain.models import DeployResult
from devflow.infra.runner import LocalRunner, SudoRunner
from devflow.ports.runner import CommandResult, CommandRunner

_VALID_SUDO_MODES: frozenset[str] = frozenset({"auto", "always", "never"})
_ALLOWED_NETLAB_DUT_OPTIONS: frozenset[str] = frozenset(
    {
        "netlab_bin",
        "netlab_profile",
        "netlab_work_dir",
        "default_netns",
        "http_port",
        "reboot_timeout_s",
        "allow_same_bank",
        "use_sudo",
    }
)


def resolve_executable_bin(
    project_root: Path,
    raw_bin: str,
    *,
    fallback_dir: Path | None = None,
) -> str:
    """Preserve bare command names and absolute paths; resolve relative paths safely."""
    candidate = raw_bin.strip()
    path = Path(candidate)
    if path.is_absolute():
        return str(path)
    if "/" in candidate or "\\" in candidate:
        primary = project_root / path
        if primary.exists() or fallback_dir is None:
            return str(primary.resolve())
        secondary = fallback_dir / path
        if secondary.exists():
            return str(secondary.resolve())
        return str(primary.resolve())
    return candidate


def resolve_netns_selection(
    default_netns: str,
    *,
    netns: str | None = None,
    host_net: bool = False,
) -> tuple[str, bool]:
    """Resolve effective network namespace and whether explicit host-network override is active."""
    if host_net and netns is not None and netns.strip():
        raise ConfigError("Cannot specify both 'netns' and 'host_net=True'.")
    use_host_net = host_net or (netns is not None and not netns.strip())
    if use_host_net:
        return ("", True)
    if netns is not None:
        return (netns.strip(), False)
    return (default_netns.strip(), False)


def select_sudo_runner(
    runner: CommandRunner,
    *,
    use_sudo: str,
    requires_root: bool,
    euid_fn: Callable[[], int],
) -> CommandRunner:
    """Wrap ``runner`` with non-interactive ``SudoRunner`` when ``use_sudo`` activates."""
    if use_sudo == "never":
        return runner
    if use_sudo == "always":
        return SudoRunner(
            runner,
            mode="always",
            non_interactive=True,
            euid_fn=euid_fn,
        )
    if requires_root:
        return SudoRunner(
            runner,
            mode="auto",
            non_interactive=True,
            euid_fn=euid_fn,
        )
    return runner


def _parse_netlab_json_doc(raw_stdout: str) -> dict[str, Any]:
    text = raw_stdout.strip()
    if not text:
        raise ExecutionError("Expected JSON stdout from netlab dut command, got empty output.")
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExecutionError(f"Invalid JSON stdout from netlab dut command: {exc}") from exc
    if not isinstance(doc, dict):
        raise ExecutionError(
            f"Expected JSON object from netlab dut command, got {type(doc).__name__}."
        )
    schema_version = doc.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ExecutionError(
            f"Unsupported netlab JSON schema_version: {schema_version!r} (expected 1)."
        )
    return doc


def _raise_mapped_netlab_error(payload: Mapping[str, Any]) -> None:
    err = payload.get("error")
    if not isinstance(err, Mapping):
        raise ExecutionError("Malformed netlab error JSON payload: missing 'error' object.")
    kind = str(err.get("kind", "execution")).strip().lower()
    message = str(err.get("message", "")).strip() or f"netlab dut failed ({kind})"

    if kind == "connectivity":
        raise ConnectivityError(message)
    if kind == "privilege":
        raise PrivilegeError(message)
    if kind == "config":
        raise ConfigError(message)
    raise ExecutionError(message)


def run_netlab_dut_json(
    runner: CommandRunner,
    argv: Sequence[str],
    *,
    is_dry: bool = False,
    cwd: Path | None = None,
) -> tuple[CommandResult, dict[str, Any] | None]:
    """Run ``netlab dut ... --json`` and map ``schema_version: 1`` success/error payloads."""
    try:
        res = runner.run(argv, cwd=cwd, check=True)
    except CommandError as exc:
        text = exc.stdout.strip()
        if text:
            try:
                doc = _parse_netlab_json_doc(text)
            except ExecutionError as parse_exc:
                # Re-raise unsupported schema_version explicitly if JSON was valid dict
                if "schema_version" in str(parse_exc):
                    raise
                doc = None
            if doc is not None and doc.get("ok") is False:
                _raise_mapped_netlab_error(doc)
        detail = exc.stderr.strip() or exc.stdout.strip() or str(exc)
        raise ExecutionError(
            f"netlab dut command failed (exit {exc.returncode}): {detail}"
        ) from exc

    if is_dry and not res.stdout.strip():
        return (res, None)

    doc = _parse_netlab_json_doc(res.stdout)
    ok_val = doc.get("ok")
    if ok_val is False:
        _raise_mapped_netlab_error(doc)
    if ok_val is not True:
        raise ExecutionError("Malformed netlab dut JSON payload: 'ok' must be boolean.")
    return (res, doc)


@dataclass(frozen=True)
class NetlabDutDeployOptions:
    """Validated options for ``NetlabDutDeployAdapter``."""

    netlab_bin: str = "netlab"
    netlab_profile: str = "physical"
    netlab_work_dir: str = ""
    default_netns: str = ""
    http_port: int = 8088
    reboot_timeout_s: float = 180.0
    allow_same_bank: bool = False
    use_sudo: str = "auto"


class NetlabDutDeployAdapter:
    """``DeployAdapter`` upgrading DUT firmware via ``netlab dut upgrade --json``."""

    name: str = "netlab_dut"

    def __init__(
        self,
        options: Mapping[str, Any] | NetlabDutDeployOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
        euid_fn: Callable[[], int] | None = None,
    ) -> None:
        if isinstance(options, NetlabDutDeployOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = NetlabDutDeployOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._project_root = Path(project_root) if project_root is not None else Path(".")
        self._euid_fn: Callable[[], int] = (
            euid_fn if euid_fn is not None else (lambda: os.geteuid())
        )

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> NetlabDutDeployOptions:
        """Strictly validate ``deploy.netlab_dut`` options into ``NetlabDutDeployOptions``."""
        data = ensure_options_mapping(raw_options, context="deploy.netlab_dut.options")
        reject_unknown_keys(
            data, _ALLOWED_NETLAB_DUT_OPTIONS, context="deploy.netlab_dut.options"
        )

        netlab_bin = require_str(
            data.get("netlab_bin", "netlab"),
            field="deploy.netlab_dut.options.netlab_bin",
            allow_empty=False,
        )
        netlab_profile = require_str(
            data.get("netlab_profile", "physical"),
            field="deploy.netlab_dut.options.netlab_profile",
            allow_empty=False,
        )
        netlab_work_dir = require_str(
            data.get("netlab_work_dir", ""),
            field="deploy.netlab_dut.options.netlab_work_dir",
            allow_empty=True,
        )
        default_netns = require_str(
            data.get("default_netns", ""),
            field="deploy.netlab_dut.options.default_netns",
            allow_empty=True,
            allow_whitespace=False,
        )
        http_port = require_port(
            data.get("http_port", 8088),
            field="deploy.netlab_dut.options.http_port",
        )
        reboot_timeout_s = require_positive_float(
            data.get("reboot_timeout_s", 180.0),
            field="deploy.netlab_dut.options.reboot_timeout_s",
        )
        allow_same_bank = require_bool(
            data.get("allow_same_bank", False),
            field="deploy.netlab_dut.options.allow_same_bank",
        )
        use_sudo = require_choice(
            data.get("use_sudo", "auto"),
            _VALID_SUDO_MODES,
            field="deploy.netlab_dut.options.use_sudo",
        )

        return NetlabDutDeployOptions(
            netlab_bin=netlab_bin,
            netlab_profile=netlab_profile,
            netlab_work_dir=netlab_work_dir,
            default_netns=default_netns,
            http_port=http_port,
            reboot_timeout_s=reboot_timeout_s,
            allow_same_bank=allow_same_bank,
            use_sudo=use_sudo,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | NetlabDutDeployOptions | None
    ) -> NetlabDutDeployOptions:
        if options is None:
            return self.options
        if isinstance(options, NetlabDutDeployOptions):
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
        netns: str | None = None,
        host_net: bool = False,
        http_port: int | None = None,
        reboot: bool = True,
        reboot_timeout_s: float | None = None,
        allow_same_bank: bool | None = None,
    ) -> DeployResult:
        """Invoke ``netlab dut upgrade --json`` and map result or structured error."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        raw_image = image if image is not None else target
        if raw_image is None or not str(raw_image).strip():
            raise ConfigError(
                "Firmware image path is required for NetlabDutDeployAdapter."
            )
        image_path = resolve_project_path(root, str(raw_image).strip())

        require_bool(host_net, field="host_net")
        require_bool(reboot, field="reboot")
        effective_netns, use_host_net = resolve_netns_selection(
            opts.default_netns,
            netns=netns,
            host_net=host_net,
        )
        effective_port = (
            require_port(http_port, field="http_port")
            if http_port is not None
            else opts.http_port
        )
        effective_timeout = (
            require_positive_float(reboot_timeout_s, field="reboot_timeout_s")
            if reboot_timeout_s is not None
            else opts.reboot_timeout_s
        )
        effective_allow_same = (
            opts.allow_same_bank
            if allow_same_bank is None
            else require_bool(allow_same_bank, field="allow_same_bank")
        )

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)
        exec_runner = select_sudo_runner(
            active_runner,
            use_sudo=opts.use_sudo,
            requires_root=bool(effective_netns) and not is_dry,
            euid_fn=self._euid_fn,
        )

        netlab_exe = resolve_executable_bin(root, opts.netlab_bin)
        argv: list[str] = [netlab_exe, "--profile", opts.netlab_profile]
        if opts.netlab_work_dir.strip():
            argv.extend(
                ["--work-dir", str(resolve_project_path(root, opts.netlab_work_dir.strip()))]
            )
        argv.extend(["dut", "upgrade", str(image_path)])
        if use_host_net:
            argv.append("--host-net")
        elif effective_netns:
            argv.extend(["--netns", effective_netns])
        argv.extend(["--port", str(effective_port)])
        if not reboot:
            argv.append("--no-reboot")
        if effective_allow_same:
            argv.append("--allow-same-bank")
        argv.extend(["--timeout", str(effective_timeout)])
        if is_dry:
            argv.append("--dry-run")
        argv.append("--json")

        cmd_res, payload = run_netlab_dut_json(exec_runner, argv, is_dry=is_dry, cwd=root)
        ns_label = effective_netns or ("host-net" if use_host_net else "profile")
        host_label = f"{opts.netlab_profile}:{ns_label}"

        if payload is None:
            return DeployResult(
                target=image_path.name,
                host=host_label,
                succeeded=True,
                duration_seconds=cmd_res.duration_s,
                deployed_paths=(str(image_path),),
                summary=f"Dry-run DUT upgrade for {image_path.name} ({host_label})",
                log_path=None,
            )

        upgrade_doc = payload.get("upgrade")
        if not isinstance(upgrade_doc, Mapping):
            raise ExecutionError(
                "Malformed netlab dut upgrade JSON payload: missing 'upgrade' object."
            )

        image_name = str(upgrade_doc.get("image_name", image_path.name))
        image_bytes = upgrade_doc.get("image_bytes", 0)
        bank_switched = upgrade_doc.get("bank_switched")
        rebooted = bool(upgrade_doc.get("rebooted", False))
        pre_boot = upgrade_doc.get("pre_boot")
        post_boot = upgrade_doc.get("post_boot")
        pre_bank = (
            str(pre_boot.get("active_bank", "unknown"))
            if isinstance(pre_boot, Mapping)
            else "unknown"
        )
        post_bank = (
            str(post_boot.get("active_bank", "unknown"))
            if isinstance(post_boot, Mapping)
            else "unknown"
        )
        recovery_s = upgrade_doc.get("reboot_recovery_s")
        duration = (
            float(cmd_res.duration_s)
            if cmd_res.duration_s > 0.0 or recovery_s is None
            else float(recovery_s)
        )
        summary = (
            f"Upgraded DUT with {image_name} ({image_bytes} bytes, "
            f"rebooted={rebooted}, bank_switched={bank_switched}, "
            f"bank={pre_bank}->{post_bank})"
        )
        return DeployResult(
            target=image_name,
            host=host_label,
            succeeded=True,
            duration_seconds=duration,
            deployed_paths=(str(image_path),),
            summary=summary,
            log_path=None,
        )


__all__ = [
    "NetlabDutDeployAdapter",
    "NetlabDutDeployOptions",
    "resolve_executable_bin",
    "resolve_netns_selection",
    "run_netlab_dut_json",
    "select_sudo_runner",
]
