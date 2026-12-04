"""Netlab verification adapter supporting DUT probe, status telemetry, and pytest scenarios."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.adapters.build_command import (
    coerce_extra_args_tokens,
    resolve_project_path,
    select_build_runner,
)
from devflow.adapters.deploy_netlab_dut import (
    resolve_executable_bin,
    resolve_netns_selection,
    run_netlab_dut_json,
    select_sudo_runner,
)
from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_bool,
    require_choice,
    require_str,
    require_str_tuple,
)
from devflow.adapters.verify_pytest import resolve_scenario_target
from devflow.domain.exceptions import CommandError, ConfigError, ExecutionError
from devflow.domain.models import VerifyResult
from devflow.infra.runner import LocalRunner
from devflow.ports.runner import CommandRunner

_VALID_SUDO_MODES: frozenset[str] = frozenset({"auto", "always", "never"})
_FAIL_VERDICTS: frozenset[str] = frozenset({"FAIL", "INVALID", "INCONCLUSIVE"})
_ALLOWED_NETLAB_VERIFY_OPTIONS: frozenset[str] = frozenset(
    {
        "netlab_bin",
        "pytest_bin",
        "netlab_profile",
        "netlab_work_dir",
        "default_netns",
        "scenario_root",
        "use_sudo",
        "default_pytest_args",
    }
)


@dataclass(frozen=True)
class NetlabArtifacts:
    """Discovered ``Scorecard`` and ``captures/manifest.json`` artifacts."""

    scorecards: tuple[tuple[Path, dict[str, Any]], ...] = ()
    manifest_path: Path | None = None
    manifest_entries: tuple[dict[str, Any], ...] = ()
    capture_files: tuple[str, ...] = ()


def discover_netlab_artifacts(evidence_dir: Path) -> NetlabArtifacts:
    """Discover and validate ``Scorecard`` JSONs and ``captures/manifest.json`` under ``evidence_dir``."""
    if not evidence_dir.is_dir():
        return NetlabArtifacts()

    manifest_candidate = evidence_dir / "captures" / "manifest.json"
    manifest_path: Path | None = None
    manifest_entries: list[dict[str, Any]] = []
    capture_files: list[str] = []

    if manifest_candidate.is_file():
        try:
            manifest_doc = json.loads(manifest_candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExecutionError(
                f"Invalid capture manifest JSON '{manifest_candidate}': {exc}"
            ) from exc
        if not isinstance(manifest_doc, dict):
            raise ExecutionError(
                f"Expected JSON object in capture manifest '{manifest_candidate}'."
            )
        sv = manifest_doc.get("schema_version")
        if isinstance(sv, bool) or sv != 1:
            raise ExecutionError(
                f"Unsupported capture manifest schema_version in '{manifest_candidate}': {sv!r}"
            )
        manifest_path = manifest_candidate
        raw_entries = manifest_doc.get("entries", ())
        if isinstance(raw_entries, list):
            for entry in raw_entries:
                if isinstance(entry, dict):
                    manifest_entries.append(entry)
                    files_map = entry.get("files", {})
                    if isinstance(files_map, Mapping):
                        for point_info in files_map.values():
                            if isinstance(point_info, Mapping) and point_info.get("path"):
                                capture_files.append(str(point_info["path"]))

    scorecards: list[tuple[Path, dict[str, Any]]] = []
    for json_path in sorted(evidence_dir.rglob("*.json")):
        if manifest_path is not None and json_path.resolve() == manifest_path.resolve():
            continue
        is_scorecard_name = "scorecard" in json_path.name.lower()
        try:
            doc = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if is_scorecard_name:
                raise ExecutionError(
                    f"Invalid Scorecard JSON artifact '{json_path}': {exc}"
                ) from exc
            continue
        if not isinstance(doc, dict):
            if is_scorecard_name:
                raise ExecutionError(
                    f"Expected JSON object in Scorecard artifact '{json_path}'."
                )
            continue
        if is_scorecard_name or ("test_id" in doc and "verdict" in doc):
            sv = doc.get("schema_version")
            if isinstance(sv, bool) or sv != 1:
                raise ExecutionError(
                    f"Unsupported Scorecard schema_version in '{json_path}': {sv!r}"
                )
            if "test_id" not in doc or "verdict" not in doc:
                raise ExecutionError(
                    f"Malformed Scorecard artifact '{json_path}': missing 'test_id' or 'verdict'."
                )
            scorecards.append((json_path, doc))

    return NetlabArtifacts(
        scorecards=tuple(scorecards),
        manifest_path=manifest_path,
        manifest_entries=tuple(manifest_entries),
        capture_files=tuple(capture_files),
    )


@dataclass(frozen=True)
class NetlabVerifyOptions:
    """Validated options for ``NetlabVerifyAdapter``."""

    netlab_bin: str = "netlab"
    pytest_bin: str = "pytest"
    netlab_profile: str = "physical"
    netlab_work_dir: str = ""
    default_netns: str = ""
    scenario_root: str = "tests/scenarios"
    use_sudo: str = "auto"
    default_pytest_args: tuple[str, ...] = ()


class NetlabVerifyAdapter:
    """``VerifyAdapter`` wrapping ``netlab dut probe|status`` and ``netlab`` pytest scenarios."""

    name: str = "netlab"

    def __init__(
        self,
        options: Mapping[str, Any] | NetlabVerifyOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
        euid_fn: Callable[[], int] | None = None,
    ) -> None:
        if isinstance(options, NetlabVerifyOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = NetlabVerifyOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._project_root = Path(project_root) if project_root is not None else Path(".")
        self._euid_fn: Callable[[], int] = (
            euid_fn if euid_fn is not None else (lambda: os.geteuid())
        )

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> NetlabVerifyOptions:
        """Strictly validate ``verify.netlab`` options into ``NetlabVerifyOptions``."""
        data = ensure_options_mapping(raw_options, context="verify.netlab.options")
        reject_unknown_keys(
            data, _ALLOWED_NETLAB_VERIFY_OPTIONS, context="verify.netlab.options"
        )

        netlab_bin = require_str(
            data.get("netlab_bin", "netlab"),
            field="verify.netlab.options.netlab_bin",
            allow_empty=False,
        )
        pytest_bin = require_str(
            data.get("pytest_bin", "pytest"),
            field="verify.netlab.options.pytest_bin",
            allow_empty=False,
        )
        netlab_profile = require_str(
            data.get("netlab_profile", "physical"),
            field="verify.netlab.options.netlab_profile",
            allow_empty=False,
        )
        netlab_work_dir = require_str(
            data.get("netlab_work_dir", ""),
            field="verify.netlab.options.netlab_work_dir",
            allow_empty=True,
        )
        default_netns = require_str(
            data.get("default_netns", ""),
            field="verify.netlab.options.default_netns",
            allow_empty=True,
            allow_whitespace=False,
        )
        scenario_root = require_str(
            data.get("scenario_root", "tests/scenarios"),
            field="verify.netlab.options.scenario_root",
            allow_empty=False,
        )
        use_sudo = require_choice(
            data.get("use_sudo", "auto"),
            _VALID_SUDO_MODES,
            field="verify.netlab.options.use_sudo",
        )
        default_pytest_args = require_str_tuple(
            data.get("default_pytest_args", ()),
            field="verify.netlab.options.default_pytest_args",
        )

        return NetlabVerifyOptions(
            netlab_bin=netlab_bin,
            pytest_bin=pytest_bin,
            netlab_profile=netlab_profile,
            netlab_work_dir=netlab_work_dir,
            default_netns=default_netns,
            scenario_root=scenario_root,
            use_sudo=use_sudo,
            default_pytest_args=default_pytest_args,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | NetlabVerifyOptions | None
    ) -> NetlabVerifyOptions:
        if options is None:
            return self.options
        if isinstance(options, NetlabVerifyOptions):
            return options
        return self.validate_options(options)

    def _run_dut_subcommand(
        self,
        root: Path,
        opts: NetlabVerifyOptions,
        *,
        action: str,
        suite: str,
        dry_run: bool,
        netns: str | None,
        host_net: bool,
    ) -> VerifyResult:
        effective_netns, use_host_net = resolve_netns_selection(
            opts.default_netns,
            netns=netns,
            host_net=host_net,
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
        argv.extend(["dut", action])
        if use_host_net:
            argv.append("--host-net")
        elif effective_netns:
            argv.extend(["--netns", effective_netns])
        if is_dry:
            argv.append("--dry-run")
        argv.append("--json")

        effective_suite = suite.strip() or f"netlab:{'probe' if action == 'probe' else 'stats'}"
        cmd_res, payload = run_netlab_dut_json(exec_runner, argv, is_dry=is_dry, cwd=root)

        if payload is None:
            return VerifyResult(
                suite=effective_suite,
                passed=True,
                total=0,
                failed=0,
                skipped=0,
                duration_seconds=cmd_res.duration_s,
                summary=f"Dry-run netlab dut {action} ({opts.netlab_profile})",
                report_path=None,
                failures=(),
            )

        boot_doc = payload.get("boot_state")
        active_bank = (
            str(boot_doc.get("active_bank", "unknown"))
            if isinstance(boot_doc, Mapping)
            else "unknown"
        )
        seq = str(boot_doc.get("sequence", "")) if isinstance(boot_doc, Mapping) else ""

        if action == "probe":
            probe_doc = payload.get("probe")
            if not isinstance(probe_doc, Mapping):
                raise ExecutionError(
                    "Malformed netlab dut probe JSON payload: missing 'probe' object."
                )
            reachable = bool(probe_doc.get("reachable", False))
            hostname = str(probe_doc.get("hostname", ""))
            os_name = str(probe_doc.get("os_name", ""))
            missing = probe_doc.get("tools_missing", ())
            missing_list = [str(item) for item in missing] if isinstance(missing, Sequence) else []
            summary = (
                f"DUT probe reachable={reachable} host={hostname or 'dut'} "
                f"os={os_name or 'unknown'} bank={active_bank}"
            )
            if missing_list:
                summary += f" missing_tools={','.join(missing_list)}"
            return VerifyResult(
                suite=effective_suite,
                passed=reachable,
                total=1,
                failed=0 if reachable else 1,
                skipped=0,
                duration_seconds=cmd_res.duration_s,
                summary=summary,
                report_path=None,
                failures=() if reachable else ("DUT probe reported reachable=false",),
            )

        telemetry = payload.get("telemetry")
        if not isinstance(telemetry, Mapping):
            raise ExecutionError(
                "Malformed netlab dut status JSON payload: missing 'telemetry' object."
            )
        uptime = telemetry.get("uptime", "")
        summary = f"DUT stats uptime={uptime!r} bank={active_bank} seq={seq}"
        return VerifyResult(
            suite=effective_suite,
            passed=True,
            total=1,
            failed=0,
            skipped=0,
            duration_seconds=cmd_res.duration_s,
            summary=summary,
            report_path=None,
            failures=(),
        )

    def _run_scenario(
        self,
        root: Path,
        opts: NetlabVerifyOptions,
        *,
        suite: str,
        dry_run: bool,
        scenario: str,
        extra_args: Sequence[str] | str | None,
        evidence_dir: Path | None,
    ) -> VerifyResult:
        base_scenario_root = resolve_project_path(root, opts.scenario_root)
        target, k_args = resolve_scenario_target(
            base_scenario_root,
            scenario,
            extra_bases=(root,),
        )

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)
        exec_runner = select_sudo_runner(
            active_runner,
            use_sudo=opts.use_sudo,
            requires_root=not is_dry,
            euid_fn=self._euid_fn,
        )

        if evidence_dir is not None and not is_dry:
            evidence_dir.mkdir(parents=True, exist_ok=True)

        pytest_exe = resolve_executable_bin(root, opts.pytest_bin)
        argv: list[str] = [pytest_exe, target, "--profile", opts.netlab_profile]
        if opts.netlab_work_dir.strip():
            argv.extend(
                ["--work-dir", str(resolve_project_path(root, opts.netlab_work_dir.strip()))]
            )
        if evidence_dir is not None:
            argv.extend(["--artifact-dir", str(evidence_dir)])
        if is_dry:
            argv.append("--dry-run")
        argv.extend(k_args)
        argv.extend(opts.default_pytest_args)
        argv.extend(coerce_extra_args_tokens(extra_args))

        effective_suite = suite.strip() or "netlab"
        returncode = 0
        stdout = ""
        stderr = ""
        duration_s = 0.0
        try:
            res = exec_runner.run(argv, cwd=root, check=True)
            stdout = res.stdout
            stderr = res.stderr
            duration_s = res.duration_s
        except CommandError as exc:
            returncode = exc.returncode
            stdout = exc.stdout
            stderr = exc.stderr

        if is_dry:
            return VerifyResult(
                suite=effective_suite,
                passed=True,
                total=0,
                failed=0,
                skipped=0,
                duration_seconds=duration_s,
                summary=f"Dry-run netlab scenario target '{target}'",
                report_path=None,
                failures=(),
            )

        artifacts = (
            discover_netlab_artifacts(evidence_dir)
            if evidence_dir is not None
            else NetlabArtifacts()
        )
        failures: list[str] = []
        verdict_parts: list[str] = []
        failed_count = 0

        for sc_path, sc_doc in artifacts.scorecards:
            test_id = str(sc_doc.get("test_id", sc_path.stem))
            verdict = str(sc_doc.get("verdict", "")).upper()
            sc_summary = str(sc_doc.get("summary", ""))
            verdict_parts.append(f"{test_id}={verdict} ({sc_path})")
            if verdict in _FAIL_VERDICTS:
                failed_count += 1
                msg = f"{test_id} [{verdict}]: {sc_summary}" if sc_summary else f"{test_id} [{verdict}]"
                raw_checks = sc_doc.get("checks", ())
                if isinstance(raw_checks, list):
                    failed_checks = [
                        f"{c.get('name', 'check')}={c.get('actual', '')} (expected {c.get('expected', '')})"
                        for c in raw_checks
                        if isinstance(c, Mapping) and c.get("passed") is False
                    ]
                    if failed_checks:
                        msg = f"{msg} ({'; '.join(failed_checks)})"
                failures.append(msg)

        if artifacts.scorecards:
            total = len(artifacts.scorecards)
            passed = (returncode == 0) and (failed_count == 0)
        else:
            passed = returncode == 0
            total = 0 if passed else 1
            failed_count = 0 if passed else 1

        if not passed and not failures:
            detail = stderr.strip() or stdout.strip() or f"pytest exited with code {returncode}"
            failures.append(detail)

        summary_segments: list[str] = []
        if verdict_parts:
            summary_segments.append(f"Scorecards: {'; '.join(verdict_parts)}")
        else:
            summary_segments.append(
                f"netlab scenario {'passed' if passed else f'failed (exit {returncode})'}"
            )
        if artifacts.manifest_path is not None:
            summary_segments.append(
                f"Captures: {artifacts.manifest_path} "
                f"(entries={len(artifacts.manifest_entries)}, files={len(artifacts.capture_files)})"
            )

        report_path: str | None = None
        if evidence_dir is not None and (artifacts.scorecards or artifacts.manifest_path is not None):
            report_path = str(evidence_dir)

        return VerifyResult(
            suite=effective_suite,
            passed=passed,
            total=total,
            failed=failed_count,
            skipped=0,
            duration_seconds=duration_s,
            summary=" | ".join(summary_segments),
            report_path=report_path,
            failures=tuple(failures),
        )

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
        netns: str | None = None,
        host_net: bool = False,
        extra_args: Sequence[str] | str | None = None,
        evidence_dir: Path | None = None,
    ) -> VerifyResult:
        """Run ``netlab`` probe, stats, or pytest scenario verification."""
        require_bool(probe, field="probe")
        require_bool(stats, field="stats")
        require_bool(host_net, field="host_net")
        if probe and stats:
            raise ConfigError("Cannot specify both probe=True and stats=True.")
        if (probe or stats) and scenario.strip():
            raise ConfigError("Cannot specify scenario with probe=True or stats=True.")

        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)

        if probe:
            return self._run_dut_subcommand(
                root,
                opts,
                action="probe",
                suite=suite,
                dry_run=dry_run,
                netns=netns,
                host_net=host_net,
            )
        if stats:
            return self._run_dut_subcommand(
                root,
                opts,
                action="status",
                suite=suite,
                dry_run=dry_run,
                netns=netns,
                host_net=host_net,
            )
        return self._run_scenario(
            root,
            opts,
            suite=suite,
            dry_run=dry_run,
            scenario=scenario,
            extra_args=extra_args,
            evidence_dir=evidence_dir,
        )


__all__ = [
    "NetlabArtifacts",
    "NetlabVerifyAdapter",
    "NetlabVerifyOptions",
    "discover_netlab_artifacts",
]
