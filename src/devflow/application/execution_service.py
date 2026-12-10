"""Independent execution service for status, build, deploy, verify, and pipeline."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from devflow.adapters.registry import AdapterRegistry
from devflow.application._common import (
    accepts_kwarg,
    ensure_presenter,
    invoke_with_supported_kwargs,
    resolve_run_id,
    safe_segment,
    utc_file_stamp,
    utc_now_iso,
)
from devflow.config.models import AdapterSectionConfig, DevflowConfig
from devflow.domain.exceptions import (
    ConfigError,
    ConnectivityError,
    DevflowError,
    ExecutionError,
    PrivilegeError,
)
from devflow.domain.models import (
    BuildResult,
    DeployResult,
    EvidenceRef,
    GitCommandResult,
    SourceStatus,
    StageRecord,
    TriageFinding,
    VerifyResult,
    WorkItemState,
)
from devflow.domain.stages import Stage, StagePolicy, StageStatus
from devflow.ports.presenter import ConsolePresenter
from devflow.ports.runner import CommandRunner
from devflow.ports.store import StateStore

_VALID_VERIFY_MODES: frozenset[str] = frozenset({"scenario", "probe", "stats", "default"})
_DIAGNOSTIC_VERIFY_MODES: frozenset[str] = frozenset({"probe", "stats"})
_INVALIDATABLE_STATUSES: frozenset[StageStatus] = frozenset(
    {
        StageStatus.AWAITING_APPROVAL,
        StageStatus.APPROVED,
        StageStatus.PASSED,
    }
)


@dataclass(frozen=True)
class StatusOutcome:
    """Result of ``ExecutionService.status``."""

    run_id: str | None = None
    work_state: WorkItemState | None = None
    source: SourceStatus | None = None
    dut_probe: VerifyResult | None = None
    probe_error: str = ""
    evidence_path: str | None = None
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "work_state": self.work_state.to_dict() if self.work_state is not None else None,
            "source": self.source.to_dict() if self.source is not None else None,
            "dut_probe": self.dut_probe.to_dict() if self.dut_probe is not None else None,
            "probe_error": self.probe_error,
            "evidence_path": self.evidence_path,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class GitOutcome:
    """Result of ``ExecutionService.git``."""

    result: GitCommandResult
    dry_run: bool = False

    @property
    def succeeded(self) -> bool:
        return self.result.succeeded

    def to_dict(self) -> dict[str, Any]:
        return {
            "result": self.result.to_dict(),
            "succeeded": self.succeeded,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class BuildOutcome:
    """Result of ``ExecutionService.build``."""

    result: BuildResult
    triage_findings: tuple[TriageFinding, ...] = ()
    triage_raw_output: str = ""
    run_id: str | None = None
    evidence_path: str | None = None
    triage_evidence_path: str | None = None
    dry_run: bool = False

    @property
    def succeeded(self) -> bool:
        return self.result.succeeded

    def to_dict(self) -> dict[str, Any]:
        return {
            "result": self.result.to_dict(),
            "succeeded": self.succeeded,
            "triage_findings": [item.to_dict() for item in self.triage_findings],
            "triage_raw_output": self.triage_raw_output,
            "run_id": self.run_id,
            "evidence_path": self.evidence_path,
            "triage_evidence_path": self.triage_evidence_path,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class DeployOutcome:
    """Result of ``ExecutionService.deploy``."""

    result: DeployResult
    run_id: str | None = None
    evidence_path: str | None = None
    dry_run: bool = False

    @property
    def succeeded(self) -> bool:
        return self.result.succeeded

    def to_dict(self) -> dict[str, Any]:
        return {
            "result": self.result.to_dict(),
            "succeeded": self.succeeded,
            "run_id": self.run_id,
            "evidence_path": self.evidence_path,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class VerifyOutcome:
    """Aggregated outcome of one or more verification suite runs."""

    results: tuple[VerifyResult, ...]
    passed: bool
    run_id: str | None = None
    evidence_paths: tuple[str, ...] = ()
    artifact_dirs: tuple[str, ...] = ()
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "results": [item.to_dict() for item in self.results],
            "passed": self.passed,
            "run_id": self.run_id,
            "evidence_paths": list(self.evidence_paths),
            "artifact_dirs": list(self.artifact_dirs),
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class PipelineOutcome:
    """End-to-end outcome of ``ExecutionService.pipeline``."""

    succeeded: bool
    aborted_at: str | None = None
    status: StatusOutcome | None = None
    build: BuildOutcome | None = None
    deploy: DeployOutcome | None = None
    verify: VerifyOutcome | None = None
    run_id: str | None = None
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": self.succeeded,
            "aborted_at": self.aborted_at,
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "status": self.status.to_dict() if self.status is not None else None,
            "build": self.build.to_dict() if self.build is not None else None,
            "deploy": self.deploy.to_dict() if self.deploy is not None else None,
            "verify": self.verify.to_dict() if self.verify is not None else None,
        }


class ExecutionService:
    """Executes tool commands independently and records run evidence when active."""

    def __init__(
        self,
        config: DevflowConfig,
        store: StateStore,
        registry: AdapterRegistry,
        runner: CommandRunner | None = None,
        presenter: ConsolePresenter | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._registry = registry
        self._runner = runner
        self._presenter = ensure_presenter(presenter)

    def _stream_to_presenter(self, *, enabled: bool = True) -> AbstractContextManager[None]:
        if not enabled or self._runner is None:
            return nullcontext()
        stream_ctx = getattr(self._runner, "stream_context", None)
        if not callable(stream_ctx):
            return nullcontext()
        return stream_ctx(
            on_stdout=lambda line: self._presenter.stream_line(line, is_stderr=False),
            on_stderr=lambda line: self._presenter.stream_line(line, is_stderr=True),
        )

    def _emit_build_context(
        self,
        *,
        effective_target: str | None,
        clean: bool,
        env_name: str | None,
    ) -> None:
        opts = self._config.build.options
        adapter_name = self._config.build.adapter
        resolved_profile = effective_target or str(opts.get("default_profile", "") or "default")
        if adapter_name == "remote_ssh":
            host = str(opts.get("host", "")).strip()
            user = str(opts.get("user", "")).strip()
            port = opts.get("port", 22)
            remote_dir = str(opts.get("remote_source_dir", "")).strip()
            if host:
                endpoint = f"{user}@{host}:{port}" if user else f"{host}:{port}"
                self._presenter.info(f"Build target : {endpoint} (profile={resolved_profile})")
            if remote_dir:
                self._presenter.info(f"Remote source: {remote_dir}")
        else:
            cwd = str(opts.get("cwd", ".") or ".")
            self._presenter.info(f"Build target : profile={resolved_profile}, cwd={cwd}")
        flags: list[str] = []
        if clean:
            flags.append("clean=yes")
        if env_name:
            flags.append(f"env={env_name}")
        if flags:
            self._presenter.info("Build options: " + ", ".join(flags))

    def status(
        self,
        *,
        run_id: str | None = None,
        netns: str | None = None,
        host_net: bool = False,
        dry_run: bool = False,
        probe_dut: bool | None = None,
    ) -> StatusOutcome:
        """Inspect source repository, active run state, and optional DUT probe."""
        self._presenter.step("Inspecting workspace and workflow status")
        resolved_run_id = resolve_run_id(self._store, run_id, required=False)
        work_state = (
            self._store.load_state(resolved_run_id) if resolved_run_id is not None else None
        )

        source_status: SourceStatus | None = None
        if self._config.source.enabled:
            source_adapter = self._registry.resolve(
                "source",
                self._config.source.adapter,
                self._config.source.options,
                runner=self._runner,
                project_root=self._config.project_root,
            )
            with self._presenter.live_status(
                f"Checking source repository ({self._config.source.adapter})..."
            ):
                source_status = invoke_with_supported_kwargs(
                    source_adapter.inspect_status,
                    self._config.project_root,
                    self._config.source.options,
                    optional_kwargs={"dry_run": dry_run},
                )

        dut_probe: VerifyResult | None = None
        probe_error = ""
        probe_suite = self._find_probe_suite()
        should_probe = (
            probe_dut
            if probe_dut is not None
            else (probe_suite is not None and (netns is not None or host_net or probe_suite[1].adapter == "netlab"))
        )
        if should_probe and probe_suite is not None:
            suite_name, suite_cfg = probe_suite
            verify_adapter = self._registry.resolve(
                "verify",
                suite_cfg.adapter,
                suite_cfg.options,
                runner=self._runner,
                project_root=self._config.project_root,
            )
            try:
                with self._presenter.live_status(f"Probing target DUT ({suite_name})..."):
                    dut_probe = invoke_with_supported_kwargs(
                        verify_adapter.verify,
                        self._config.project_root,
                        suite_cfg.options,
                        suite=suite_name,
                        dry_run=dry_run,
                        probe=True,
                        optional_kwargs={"netns": netns, "host_net": host_net},
                    )
            except (ConnectivityError, ExecutionError, PrivilegeError) as exc:
                probe_error = str(exc)
                self._presenter.warn(f"DUT probe unavailable: {probe_error}")

        evidence_path: str | None = None
        if resolved_run_id is not None and not dry_run:
            stamp = utc_file_stamp()
            payload: dict[str, Any] = {
                "kind": "status",
                "recorded_at": utc_now_iso(),
                "summary": source_status.summary if source_status is not None else "Source disabled",
                "source": source_status.to_dict() if source_status is not None else None,
                "dut_probe": dut_probe.to_dict() if dut_probe is not None else None,
                "probe_error": probe_error,
            }
            ev_file = self._store.write_evidence_json(
                resolved_run_id, f"status_{stamp}", payload
            )
            evidence_path = str(ev_file)

        return StatusOutcome(
            run_id=resolved_run_id,
            work_state=work_state,
            source=source_status,
            dut_probe=dut_probe,
            probe_error=probe_error,
            evidence_path=evidence_path,
            dry_run=dry_run,
        )

    def git(
        self,
        git_args: Sequence[str],
        *,
        repo: str | None = None,
        target: str = "auto",
        allow_destructive: bool = False,
        dry_run: bool = False,
    ) -> GitOutcome:
        """Execute a git command via the configured source adapter (remote SSH or local)."""
        if not self._config.source.enabled:
            raise ConfigError("Source adapter is disabled in configuration.")

        source_adapter = self._registry.resolve(
            "source",
            self._config.source.adapter,
            self._config.source.options,
            runner=self._runner,
            project_root=self._config.project_root,
        )
        run_git_fn = getattr(source_adapter, "run_git", None)
        if not callable(run_git_fn):
            raise ConfigError(
                f"Source adapter '{self._config.source.adapter}' does not support git command execution."
            )

        repo_suffix = f", repo={repo}" if repo else ""
        self._presenter.step(
            f"Running git command ({self._config.source.adapter}, target={target}{repo_suffix})"
        )
        with self._presenter.live_status("Executing git command..."):
            git_result = invoke_with_supported_kwargs(
                run_git_fn,
                tuple(str(arg) for arg in git_args),
                self._config.project_root,
                self._config.source.options,
                optional_kwargs={
                    "repo": repo,
                    "target": target,
                    "allow_destructive": allow_destructive,
                    "dry_run": dry_run,
                },
            )

        return GitOutcome(result=git_result, dry_run=dry_run)

    def build(
        self,
        *,
        run_id: str | None = None,
        profile: str | None = None,
        target: str | None = None,
        clean: bool = False,
        env_name: str | None = None,
        triage: bool = False,
        extra_args: Sequence[str] | str | None = None,
        dry_run: bool = False,
    ) -> BuildOutcome:
        """Execute build adapter freely; record evidence and mark downstream STALE if active."""
        if not self._config.build.enabled:
            raise ConfigError("Build adapter is disabled in configuration.")

        resolved_run_id = resolve_run_id(self._store, run_id, required=False)
        self._presenter.step(f"Running build ({self._config.build.adapter})")

        build_adapter = self._registry.resolve(
            "build",
            self._config.build.adapter,
            self._config.build.options,
            runner=self._runner,
            project_root=self._config.project_root,
        )

        effective_target = target if target is not None else profile
        self._emit_build_context(
            effective_target=effective_target,
            clean=clean,
            env_name=env_name,
        )
        optional_kwargs: dict[str, Any] = {}
        if profile is not None:
            optional_kwargs["profile"] = profile
        if clean:
            optional_kwargs["clean"] = True
        if env_name is not None:
            optional_kwargs["env_name"] = env_name
        if extra_args:
            optional_kwargs["extra_args"] = extra_args

        try:
            with self._stream_to_presenter(enabled=not dry_run):
                build_result = invoke_with_supported_kwargs(
                    build_adapter.build,
                    self._config.project_root,
                    self._config.build.options,
                    target=effective_target,
                    dry_run=dry_run,
                    optional_kwargs=optional_kwargs,
                )
        except DevflowError as exc:
            self._presenter.error(f"Build failed: {exc}")
            triage_findings: tuple[TriageFinding, ...] = ()
            triage_raw = ""
            if triage and not isinstance(exc, (ConfigError, ConnectivityError, PrivilegeError)):
                try:
                    with self._presenter.live_status("Running build log triage..."):
                        triage_findings, triage_raw = self._collect_build_triage(
                            build_adapter, dry_run=dry_run
                        )
                except DevflowError:
                    pass
            if (
                resolved_run_id is not None
                and not dry_run
                and not isinstance(exc, ConfigError)
            ):
                failed_res = BuildResult(
                    target=effective_target or "",
                    succeeded=False,
                    summary=str(exc),
                )
                self._persist_build_evidence(
                    resolved_run_id,
                    failed_res,
                    triage=triage and (bool(triage_findings) or bool(triage_raw)),
                    triage_findings=triage_findings,
                    triage_raw=triage_raw,
                )
            raise

        triage_findings = ()
        triage_raw = ""
        if triage:
            with self._presenter.live_status("Running build log triage..."):
                triage_findings, triage_raw = self._collect_build_triage(
                    build_adapter, dry_run=dry_run
                )

        evidence_path: str | None = None
        triage_evidence_path: str | None = None
        if resolved_run_id is not None and not dry_run:
            evidence_path, triage_evidence_path = self._persist_build_evidence(
                resolved_run_id,
                build_result,
                triage=triage,
                triage_findings=triage_findings,
                triage_raw=triage_raw,
            )

        return BuildOutcome(
            result=build_result,
            triage_findings=triage_findings,
            triage_raw_output=triage_raw,
            run_id=resolved_run_id,
            evidence_path=evidence_path,
            triage_evidence_path=triage_evidence_path,
            dry_run=dry_run,
        )

    def deploy(
        self,
        *,
        run_id: str | None = None,
        target: str | None = None,
        image: str | Path | None = None,
        netns: str | None = None,
        host_net: bool = False,
        http_port: int | None = None,
        reboot: bool = True,
        reboot_timeout_s: float | None = None,
        allow_same_bank: bool | None = None,
        extra_args: Sequence[str] | str | None = None,
        dry_run: bool = False,
    ) -> DeployOutcome:
        """Execute deploy adapter freely; record evidence and mark downstream STALE if active."""
        resolved_run_id = resolve_run_id(self._store, run_id, required=False)

        if not self._config.deploy.enabled:
            deploy_result = DeployResult(
                target=str(target or image or self._config.deploy.adapter),
                host="localhost",
                succeeded=True,
                summary="Deploy adapter disabled in configuration (skipped)",
            )
            return DeployOutcome(
                result=deploy_result,
                run_id=resolved_run_id,
                evidence_path=None,
                dry_run=dry_run,
            )

        self._presenter.step(f"Running deploy ({self._config.deploy.adapter})")
        resolved_image = image
        if (
            resolved_image is None
            and target is None
            and resolved_run_id is not None
            and self._config.deploy.adapter == "netlab_dut"
        ):
            resolved_image = self._find_latest_build_artifact(resolved_run_id)

        deploy_adapter = self._registry.resolve(
            "deploy",
            self._config.deploy.adapter,
            self._config.deploy.options,
            runner=self._runner,
            project_root=self._config.project_root,
        )

        optional_kwargs: dict[str, Any] = {}
        if resolved_image is not None:
            optional_kwargs["image"] = resolved_image
        if netns is not None:
            optional_kwargs["netns"] = netns
        if host_net:
            optional_kwargs["host_net"] = True
        if http_port is not None:
            optional_kwargs["http_port"] = http_port
        if not reboot:
            optional_kwargs["reboot"] = False
        if reboot_timeout_s is not None:
            optional_kwargs["reboot_timeout_s"] = reboot_timeout_s
        if allow_same_bank is not None:
            optional_kwargs["allow_same_bank"] = allow_same_bank
        if extra_args:
            optional_kwargs["extra_args"] = extra_args

        effective_target = target if target is not None else (
            str(resolved_image) if resolved_image is not None else None
        )

        if effective_target:
            self._presenter.info(f"Deploy image : {effective_target}")
        if netns is not None or host_net:
            net_label = "host" if host_net else str(netns)
            self._presenter.info(f"Target netns : {net_label}")

        use_spinner = self._config.deploy.adapter == "netlab_dut" and not dry_run
        deploy_ctx: AbstractContextManager[None] = (
            self._presenter.live_status(
                "Upgrading DUT firmware via netlab (transfer, flash, reboot)..."
            )
            if use_spinner
            else self._stream_to_presenter(enabled=not dry_run)
        )

        try:
            with deploy_ctx:
                deploy_result = invoke_with_supported_kwargs(
                    deploy_adapter.deploy,
                    self._config.project_root,
                    self._config.deploy.options,
                    target=effective_target,
                    dry_run=dry_run,
                    optional_kwargs=optional_kwargs,
                )
        except DevflowError as exc:
            if (
                resolved_run_id is not None
                and not dry_run
                and not isinstance(exc, ConfigError)
            ):
                failed_res = DeployResult(
                    target=str(effective_target or self._config.deploy.adapter),
                    succeeded=False,
                    summary=str(exc),
                )
                self._persist_deploy_evidence(resolved_run_id, failed_res)
            raise

        evidence_path = (
            self._persist_deploy_evidence(resolved_run_id, deploy_result)
            if (resolved_run_id is not None and not dry_run)
            else None
        )
        return DeployOutcome(
            result=deploy_result,
            run_id=resolved_run_id,
            evidence_path=evidence_path,
            dry_run=dry_run,
        )

    def verify(
        self,
        *,
        run_id: str | None = None,
        suite: str | None = None,
        all_suites: bool = False,
        mode: str = "scenario",
        scenario: str | None = None,
        netns: str | None = None,
        host_net: bool = False,
        extra_args: Sequence[str] | str | None = None,
        dry_run: bool = False,
    ) -> VerifyOutcome:
        """Execute one suite or all enabled suites sequentially and update stage TEST."""
        normalized_mode = mode.strip().lower() if isinstance(mode, str) else ""
        if normalized_mode not in _VALID_VERIFY_MODES:
            raise ConfigError(
                f"Invalid verify mode {mode!r}; expected one of {sorted(_VALID_VERIFY_MODES)}."
            )
        if suite and all_suites:
            raise ConfigError("Cannot specify both 'suite' and 'all_suites=True'.")
        if normalized_mode in {"probe", "stats"} and scenario and scenario.strip():
            raise ConfigError(f"Cannot specify 'scenario' with mode={normalized_mode!r}.")

        resolved_run_id = resolve_run_id(self._store, run_id, required=False)
        targets = self._resolve_verify_targets(suite=suite, all_suites=all_suites)

        # Pre-resolve adapters and validate mode/scenario support before running any suite.
        prepared: list[tuple[str, AdapterSectionConfig, Any, str, Path | None, dict[str, Any]]] = []
        for suite_name, suite_cfg in targets:
            adapter = self._registry.resolve(
                "verify",
                suite_cfg.adapter,
                suite_cfg.options,
                runner=self._runner,
                project_root=self._config.project_root,
            )
            stamp = utc_file_stamp()
            suite_slug = safe_segment(suite_name, fallback="suite")
            suite_ev_dir: Path | None = None
            if not dry_run and normalized_mode in {"scenario", "default"}:
                if resolved_run_id is not None:
                    suite_ev_dir = (
                        self._store.evidence_dir(resolved_run_id) / f"{suite_slug}_{stamp}"
                    )
                else:
                    suite_ev_dir = self._resolve_adhoc_evidence_root() / f"{suite_slug}_{stamp}"

            optional_kwargs = self._build_verify_kwargs(
                adapter,
                mode=normalized_mode,
                scenario=scenario,
                netns=netns,
                host_net=host_net,
                extra_args=extra_args,
                evidence_dir=suite_ev_dir,
            )
            prepared.append(
                (suite_name, suite_cfg, adapter, stamp, suite_ev_dir, optional_kwargs)
            )

        results: list[VerifyResult] = []
        recorded_items: list[tuple[str, VerifyResult, str, Path | None]] = []
        artifact_dirs: list[str] = []

        for suite_name, suite_cfg, adapter, stamp, suite_ev_dir, optional_kwargs in prepared:
            self._presenter.step(
                f"Running verification suite '{suite_name}' ({suite_cfg.adapter}, mode={normalized_mode})"
            )
            if scenario:
                self._presenter.info(f"Scenario     : {scenario}")
            if (
                suite_ev_dir is not None
                and suite_cfg.adapter == "command"
                and "{evidence_dir}" in str(suite_cfg.options.get("cmd_template", ""))
            ):
                suite_ev_dir.mkdir(parents=True, exist_ok=True)

            is_json_subcmd = (
                suite_cfg.adapter == "netlab" and normalized_mode in {"probe", "stats"}
            )
            verify_ctx: AbstractContextManager[None] = (
                self._presenter.live_status(
                    f"Running netlab DUT {normalized_mode} ({suite_name})..."
                )
                if (is_json_subcmd and not dry_run)
                else self._stream_to_presenter(enabled=not dry_run)
            )

            try:
                with verify_ctx:
                    res = invoke_with_supported_kwargs(
                        adapter.verify,
                        self._config.project_root,
                        suite_cfg.options,
                        suite=suite_name,
                        dry_run=dry_run,
                        optional_kwargs=optional_kwargs,
                    )
            except DevflowError as exc:
                if (
                    resolved_run_id is not None
                    and not dry_run
                    and not isinstance(exc, ConfigError)
                ):
                    failed_res = VerifyResult(
                        suite=suite_name,
                        passed=False,
                        total=1,
                        failed=1,
                        skipped=0,
                        summary=str(exc),
                        failures=(str(exc),),
                    )
                    recorded_items.append((suite_name, failed_res, stamp, suite_ev_dir))
                    self._persist_verify_evidences(
                        resolved_run_id,
                        recorded_items,
                        overall_passed=False,
                        mode=normalized_mode,
                    )
                raise

            if not res.suite:
                res = VerifyResult(
                    suite=suite_name,
                    passed=res.passed,
                    total=res.total,
                    failed=res.failed,
                    skipped=res.skipped,
                    duration_seconds=res.duration_seconds,
                    summary=res.summary,
                    report_path=res.report_path,
                    failures=res.failures,
                )
            results.append(res)
            recorded_items.append((suite_name, res, stamp, suite_ev_dir))
            if suite_ev_dir is not None and suite_ev_dir.exists():
                artifact_dirs.append(str(suite_ev_dir))

        overall_passed = all(item.passed for item in results)
        evidence_paths: tuple[str, ...] = ()
        if resolved_run_id is not None and not dry_run:
            evidence_paths = self._persist_verify_evidences(
                resolved_run_id,
                recorded_items,
                overall_passed=overall_passed,
                mode=normalized_mode,
            )

        return VerifyOutcome(
            results=tuple(results),
            passed=overall_passed,
            run_id=resolved_run_id,
            evidence_paths=evidence_paths,
            artifact_dirs=tuple(artifact_dirs),
            dry_run=dry_run,
        )

    def pipeline(
        self,
        *,
        run_id: str | None = None,
        profile: str | None = None,
        clean: bool = False,
        env_name: str | None = None,
        triage: bool = False,
        skip_deploy: bool = False,
        image: str | Path | None = None,
        allow_same_bank: bool | None = None,
        suite: str | None = None,
        all_suites: bool = False,
        scenario: str | None = None,
        netns: str | None = None,
        host_net: bool = False,
        extra_args: Sequence[str] | str | None = None,
        dry_run: bool = False,
    ) -> PipelineOutcome:
        """Run ``status -> build -> (deploy) -> verify``; abort immediately if build/deploy fails."""
        resolved_run_id = resolve_run_id(self._store, run_id, required=False)

        status_out = self.status(
            run_id=resolved_run_id,
            netns=netns,
            host_net=host_net,
            dry_run=dry_run,
            probe_dut=False,
        )

        build_out: BuildOutcome | None = None
        if self._config.build.enabled:
            build_out = self.build(
                run_id=resolved_run_id,
                profile=profile,
                clean=clean,
                env_name=env_name,
                triage=triage,
                extra_args=extra_args,
                dry_run=dry_run,
            )
            if not build_out.succeeded:
                self._presenter.error("Pipeline aborted: build failed.")
                return PipelineOutcome(
                    succeeded=False,
                    aborted_at="build",
                    status=status_out,
                    build=build_out,
                    run_id=resolved_run_id,
                    dry_run=dry_run,
                )

        deploy_out: DeployOutcome | None = None
        if not skip_deploy and self._config.deploy.enabled:
            deploy_image: str | Path | None = image
            if deploy_image is None and build_out is not None and build_out.result.artifacts:
                deploy_image = build_out.result.artifacts[0]
            deploy_out = self.deploy(
                run_id=resolved_run_id,
                image=deploy_image,
                netns=netns,
                host_net=host_net,
                allow_same_bank=allow_same_bank,
                dry_run=dry_run,
            )
            if not deploy_out.succeeded:
                self._presenter.error("Pipeline aborted: deploy failed.")
                return PipelineOutcome(
                    succeeded=False,
                    aborted_at="deploy",
                    status=status_out,
                    build=build_out,
                    deploy=deploy_out,
                    run_id=resolved_run_id,
                    dry_run=dry_run,
                )

        if not self._config.verify.enabled:
            return PipelineOutcome(
                succeeded=True,
                aborted_at=None,
                status=status_out,
                build=build_out,
                deploy=deploy_out,
                verify=None,
                run_id=resolved_run_id,
                dry_run=dry_run,
            )

        verify_out = self.verify(
            run_id=resolved_run_id,
            suite=suite,
            all_suites=all_suites,
            mode="scenario",
            scenario=scenario,
            netns=netns,
            host_net=host_net,
            dry_run=dry_run,
        )
        return PipelineOutcome(
            succeeded=verify_out.passed,
            aborted_at=None if verify_out.passed else "verify",
            status=status_out,
            build=build_out,
            deploy=deploy_out,
            verify=verify_out,
            run_id=resolved_run_id,
            dry_run=dry_run,
        )

    def _find_probe_suite(self) -> tuple[str, AdapterSectionConfig] | None:
        if not self._config.verify.enabled:
            return None
        if self._config.verify.suites:
            if "netlab" in self._config.verify.suites and self._config.verify.suites["netlab"].enabled:
                return ("netlab", self._config.verify.suites["netlab"])
            enabled = self._config.verify.enabled_suites()
            for name, cfg in enabled:
                if cfg.adapter == "netlab" or str(cfg.options.get("probe_cmd", "")).strip():
                    return (name, cfg)
            return None
        if (
            self._config.verify.adapter == "netlab"
            or str(self._config.verify.options.get("probe_cmd", "")).strip()
        ):
            return ("default", AdapterSectionConfig(
                adapter=self._config.verify.adapter,
                enabled=self._config.verify.enabled,
                options=self._config.verify.options,
            ))
        return None

    def _resolve_adhoc_evidence_root(self) -> Path:
        store_root = getattr(self._store, "root_dir", None)
        if isinstance(store_root, Path):
            return store_root / "adhoc"
        raw_state = Path(self._config.workflow.state_dir)
        state_root = (
            raw_state if raw_state.is_absolute() else self._config.project_root / raw_state
        )
        return state_root / "adhoc"

    def _resolve_verify_targets(
        self,
        *,
        suite: str | None,
        all_suites: bool,
    ) -> tuple[tuple[str, AdapterSectionConfig], ...]:
        if all_suites:
            if self._config.verify.suites:
                enabled = self._config.verify.enabled_suites()
                if not enabled:
                    raise ConfigError("No enabled verify suites configured.")
                return enabled
            if not self._config.verify.enabled:
                raise ConfigError("Verify adapter is disabled in configuration.")
            return (self._config.verify.resolve_suite(None),)

        suite_name, suite_cfg = self._config.verify.resolve_suite(suite)
        if not self._config.verify.enabled or not suite_cfg.enabled:
            raise ConfigError(f"Verify suite '{suite_name}' is disabled in configuration.")
        return ((suite_name, suite_cfg),)

    def _build_verify_kwargs(
        self,
        adapter: Any,
        *,
        mode: str,
        scenario: str | None,
        netns: str | None,
        host_net: bool,
        extra_args: Sequence[str] | str | None,
        evidence_dir: Path | None,
    ) -> dict[str, Any]:
        verify_fn = adapter.verify
        kwargs: dict[str, Any] = {}
        if mode == "probe":
            if not accepts_kwarg(verify_fn, "probe"):
                raise ConfigError(
                    f"Verify adapter '{getattr(adapter, 'name', 'unknown')}' does not support probe mode."
                )
            kwargs["probe"] = True
        elif mode == "stats":
            if not accepts_kwarg(verify_fn, "stats"):
                raise ConfigError(
                    f"Verify adapter '{getattr(adapter, 'name', 'unknown')}' does not support stats mode."
                )
            kwargs["stats"] = True

        if scenario and scenario.strip():
            if not accepts_kwarg(verify_fn, "scenario"):
                raise ConfigError(
                    f"Verify adapter '{getattr(adapter, 'name', 'unknown')}' does not support --scenario."
                )
            kwargs["scenario"] = scenario.strip()

        if netns is not None and accepts_kwarg(verify_fn, "netns"):
            kwargs["netns"] = netns
        if host_net and accepts_kwarg(verify_fn, "host_net"):
            kwargs["host_net"] = True
        if extra_args and accepts_kwarg(verify_fn, "extra_args"):
            kwargs["extra_args"] = extra_args
        if evidence_dir is not None and accepts_kwarg(verify_fn, "evidence_dir"):
            kwargs["evidence_dir"] = evidence_dir
        return kwargs

    def _collect_build_triage(
        self,
        build_adapter: Any,
        *,
        dry_run: bool,
    ) -> tuple[tuple[TriageFinding, ...], str]:
        if hasattr(build_adapter, "triage_report"):
            fn = build_adapter.triage_report
            if dry_run and not accepts_kwarg(fn, "dry_run"):
                return ((), "")
            report = invoke_with_supported_kwargs(
                fn,
                self._config.project_root,
                self._config.build.options,
                optional_kwargs={"dry_run": dry_run},
            )
            findings = tuple(getattr(report, "findings", ()))
            raw_output = str(getattr(report, "raw_output", ""))
            return (findings, raw_output)

        if hasattr(build_adapter, "triage"):
            fn = build_adapter.triage
            if dry_run and not accepts_kwarg(fn, "dry_run"):
                return ((), "")
            findings = tuple(
                invoke_with_supported_kwargs(
                    fn,
                    self._config.project_root,
                    self._config.build.options,
                    optional_kwargs={"dry_run": dry_run},
                )
            )
            return (findings, "")

        raise ConfigError(
            f"Build adapter '{getattr(build_adapter, 'name', 'unknown')}' does not support triage."
        )

    def _find_latest_build_artifact(self, run_id: str) -> str | None:
        state = self._store.load_state(run_id)
        dev_record = state.stages.get(Stage.DEVELOP)
        if dev_record is None:
            return None
        for ev in reversed(dev_record.evidences):
            if ev.kind == "build":
                meta = dict(ev.metadata)
                if meta.get("succeeded", "").lower() != "true":
                    return None
                artifact = meta.get("artifact")
                return artifact if artifact else None
        return None

    def _persist_build_evidence(
        self,
        run_id: str,
        build_result: BuildResult,
        *,
        triage: bool,
        triage_findings: tuple[TriageFinding, ...],
        triage_raw: str,
    ) -> tuple[str, str | None]:
        stamp = utc_file_stamp()
        ts_iso = utc_now_iso()

        triage_ev_path: str | None = None
        if triage:
            triage_payload: dict[str, Any] = {
                "kind": "triage",
                "recorded_at": ts_iso,
                "source": self._config.build.adapter,
                "findings": [item.to_dict() for item in triage_findings],
                "raw_output": triage_raw,
                "summary": f"{len(triage_findings)} triage finding(s)",
            }
            triage_ev_path = str(
                self._store.write_evidence_json(run_id, f"triage_{stamp}", triage_payload)
            )

        build_payload: dict[str, Any] = {
            **build_result.to_dict(),
            "kind": "build",
            "recorded_at": ts_iso,
            "triage_evidence_path": triage_ev_path,
        }
        build_ev_path = str(
            self._store.write_evidence_json(run_id, f"build_{stamp}", build_payload)
        )

        meta: list[tuple[str, str]] = [
            ("succeeded", str(build_result.succeeded)),
            ("target", build_result.target),
        ]
        if build_result.artifacts:
            meta.append(("artifact", build_result.artifacts[0]))

        state = self._store.load_state(run_id)
        state = StagePolicy.record_execution_evidence(
            state,
            Stage.DEVELOP,
            evidence=EvidenceRef(
                kind="build",
                summary=build_result.summary or f"build {build_result.target}",
                path=build_ev_path,
                recorded_at=ts_iso,
                metadata=tuple(sorted(meta)),
            ),
            passed=build_result.succeeded,
            invalidate_downstream=True,
            note=build_result.summary,
            now_iso=ts_iso,
        )
        if triage and triage_ev_path is not None:
            errors = sum(1 for item in triage_findings if item.severity == "error")
            warnings = sum(1 for item in triage_findings if item.severity == "warning")
            state = StagePolicy.record_execution_evidence(
                state,
                Stage.DEVELOP,
                evidence=EvidenceRef(
                    kind="triage",
                    summary=f"{len(triage_findings)} finding(s) ({errors} error, {warnings} warning)",
                    path=triage_ev_path,
                    recorded_at=ts_iso,
                    metadata=(
                        ("error_count", str(errors)),
                        ("finding_count", str(len(triage_findings))),
                        ("warning_count", str(warnings)),
                    ),
                ),
                passed=build_result.succeeded,
                invalidate_downstream=False,
                now_iso=ts_iso,
            )

        self._store.save_state(state)
        return (build_ev_path, triage_ev_path)

    def _persist_deploy_evidence(
        self,
        run_id: str,
        deploy_result: DeployResult,
    ) -> str:
        stamp = utc_file_stamp()
        ts_iso = utc_now_iso()
        payload: dict[str, Any] = {
            **deploy_result.to_dict(),
            "kind": "deploy",
            "recorded_at": ts_iso,
        }
        ev_path = str(self._store.write_evidence_json(run_id, f"deploy_{stamp}", payload))

        ev_ref = EvidenceRef(
            kind="deploy",
            summary=deploy_result.summary or f"deploy {deploy_result.target}",
            path=ev_path,
            recorded_at=ts_iso,
            metadata=(
                ("host", deploy_result.host),
                ("succeeded", str(deploy_result.succeeded)),
                ("target", deploy_result.target),
            ),
        )
        state = self._store.load_state(run_id)
        if not deploy_result.succeeded:
            state = StagePolicy.record_execution_evidence(
                state,
                Stage.TEST,
                evidence=ev_ref,
                passed=False,
                invalidate_downstream=True,
                note=deploy_result.summary,
                now_iso=ts_iso,
            )
        else:
            test_record = state.stages.get(Stage.TEST, StageRecord(stage=Stage.TEST))
            if test_record.status in _INVALIDATABLE_STATUSES:
                next_test_status = StageStatus.STALE
            elif test_record.status == StageStatus.PENDING:
                next_test_status = StageStatus.IN_PROGRESS
            else:
                next_test_status = test_record.status
            next_test = replace(
                test_record,
                status=next_test_status,
                note=deploy_result.summary or test_record.note,
                updated_at=ts_iso,
                evidences=(*test_record.evidences, ev_ref),
            )
            next_stages = {**state.stages, Stage.TEST: next_test}
            report_record = next_stages.get(Stage.REPORT)
            if report_record is not None and report_record.status in _INVALIDATABLE_STATUSES:
                next_stages[Stage.REPORT] = replace(
                    report_record,
                    status=StageStatus.STALE,
                    updated_at=ts_iso,
                )
            state = replace(state, stages=next_stages, updated_at=ts_iso)
        self._store.save_state(state)
        return ev_path

    def _persist_verify_evidences(
        self,
        run_id: str,
        recorded_items: Sequence[tuple[str, VerifyResult, str, Path | None]],
        *,
        overall_passed: bool,
        mode: str,
    ) -> tuple[str, ...]:
        ts_iso = utc_now_iso()
        state = self._store.load_state(run_id)
        written_paths: list[str] = []
        is_diagnostic = mode in _DIAGNOSTIC_VERIFY_MODES
        ev_kind = mode if is_diagnostic else "verify"

        for idx, (suite_name, result, stamp, suite_ev_dir) in enumerate(recorded_items):
            suite_slug = safe_segment(suite_name, fallback="suite")
            payload: dict[str, Any] = {
                **result.to_dict(),
                "kind": ev_kind,
                "suite": result.suite or suite_name,
                "mode": mode,
                "recorded_at": ts_iso,
                "evidence_dir": (
                    str(suite_ev_dir)
                    if (suite_ev_dir is not None and suite_ev_dir.exists())
                    else None
                ),
            }
            ev_path = str(
                self._store.write_evidence_json(
                    run_id, f"{ev_kind}_{suite_slug}_{stamp}", payload
                )
            )
            written_paths.append(ev_path)

            meta = (
                ("failed", str(result.failed)),
                ("mode", mode),
                ("passed", str(result.passed)),
                ("skipped", str(result.skipped)),
                ("suite", result.suite or suite_name),
                ("total", str(result.total)),
            )
            ev_ref = EvidenceRef(
                kind=ev_kind,
                summary=result.summary or f"suite={result.suite or suite_name}",
                path=ev_path,
                recorded_at=ts_iso,
                metadata=meta,
            )
            if is_diagnostic:
                test_record = state.stages.get(Stage.TEST, StageRecord(stage=Stage.TEST))
                next_test = replace(
                    test_record,
                    updated_at=ts_iso,
                    evidences=(*test_record.evidences, ev_ref),
                )
                state = replace(
                    state,
                    stages={**state.stages, Stage.TEST: next_test},
                    updated_at=ts_iso,
                )
            else:
                state = StagePolicy.record_execution_evidence(
                    state,
                    Stage.TEST,
                    evidence=ev_ref,
                    passed=overall_passed,
                    invalidate_downstream=(idx == 0),
                    note=result.summary,
                    now_iso=ts_iso,
                )

        self._store.save_state(state)
        return tuple(written_paths)


__all__ = [
    "BuildOutcome",
    "DeployOutcome",
    "ExecutionService",
    "GitOutcome",
    "PipelineOutcome",
    "StatusOutcome",
    "VerifyOutcome",
]
