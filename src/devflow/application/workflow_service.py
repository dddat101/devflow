"""Workflow lifecycle application service for managing runs and 5-stage gates."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from devflow.application._common import (
    ensure_presenter,
    parse_stage,
    resolve_run_id,
    utc_now_iso,
)
from devflow.config.models import DevflowConfig
from devflow.domain.exceptions import ConfigError, GateBlockedError
from devflow.domain.models import GateOverrideRecord, StageRecord, WorkItemState
from devflow.domain.stages import Stage, StagePolicy, StageStatus
from devflow.ports.presenter import ConsolePresenter
from devflow.ports.store import StateStore

_STAGE_ARTIFACT_DEFAULTS: dict[Stage, str] = {
    Stage.ANALYZE: "01_requirements.md",
    Stage.PLAN: "02_plan.md",
    Stage.REPORT: "05_acceptance_report.md",
}


class WorkflowService:
    """Manages work-item runs, stage progression, formal gates, and approvals."""

    def __init__(
        self,
        config: DevflowConfig,
        store: StateStore,
        presenter: ConsolePresenter | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._presenter = ensure_presenter(presenter)

    def create_run(
        self,
        title: str,
        *,
        run_id: str | None = None,
        project: str | None = None,
        profile: str | None = None,
    ) -> WorkItemState:
        """Create a new work-item run, initialize templates, and activate it."""
        if not isinstance(title, str) or not title.strip():
            raise ConfigError("Run title must be a non-empty string.")
        resolved_project = project if project is not None else self._config.project.name
        resolved_profile = profile if profile is not None else self._config.project.profile
        state = self._store.create_run(
            title.strip(),
            run_id=run_id,
            project=resolved_project,
            profile=resolved_profile,
        )
        self._presenter.info(f"Created run '{state.work_id}' ({state.title})")
        return state

    def list_runs(self) -> list[WorkItemState]:
        """List all persisted work-item runs."""
        return self._store.list_runs()

    def use_run(self, run_id: str) -> WorkItemState:
        """Set ``run_id`` as the active run and return its persisted state."""
        self._store.set_active_run_id(run_id)
        state = self._store.load_state(run_id)
        self._presenter.info(f"Active run set to '{state.work_id}'")
        return state

    def get_run(self, run_id: str | None = None) -> WorkItemState:
        """Load the explicit or active run's ``WorkItemState``."""
        resolved_id = resolve_run_id(self._store, run_id, required=True)
        assert resolved_id is not None
        return self._store.load_state(resolved_id)

    def start_stage(
        self,
        stage: Stage | str,
        *,
        run_id: str | None = None,
        note: str = "",
    ) -> WorkItemState:
        """Transition ``stage`` to ``IN_PROGRESS``."""
        stage_enum = parse_stage(stage)
        state = self.get_run(run_id)
        next_state = StagePolicy.start_stage(state, stage_enum, note=note)
        self._store.save_state(next_state)
        self._presenter.step(
            f"Stage '{stage_enum.value}' -> {next_state.stages[stage_enum].status.value}"
        )
        return next_state

    def submit_stage(
        self,
        stage: Stage | str,
        *,
        run_id: str | None = None,
        artifact_path: str | None = None,
        note: str = "",
        force: bool = False,
        reason: str = "",
    ) -> WorkItemState:
        """Validate stage artifact/evidence and submit ``stage`` for approval or pass."""
        stage_enum = parse_stage(stage)
        state = self.get_run(run_id)

        if force and not reason.strip():
            raise GateBlockedError("Forcing stage submission requires a non-empty reason.")

        effective_artifact, blocked_msg = self._validate_stage_submission(
            state,
            stage_enum,
            artifact_path=artifact_path,
        )
        if blocked_msg and not force:
            raise GateBlockedError(blocked_msg)

        ts = utc_now_iso()
        required_stages = self._config.workflow.required_stages()
        next_state = StagePolicy.submit_stage(
            state,
            stage_enum,
            require_approval=required_stages,
            artifact_path=effective_artifact,
            note=note,
            force=force,
            reason=reason,
            now_iso=ts,
        )
        if force and blocked_msg and stage_enum not in required_stages:
            override = GateOverrideRecord(
                stage=stage_enum,
                reason=reason.strip(),
                blocked_stages=(stage_enum,),
                overridden_at=ts,
            )
            next_state = replace(
                next_state,
                overrides=(*next_state.overrides, override),
                updated_at=ts,
            )

        self._store.save_state(next_state)
        status_val = next_state.stages[stage_enum].status.value
        if force and blocked_msg:
            self._presenter.warn(
                f"Stage '{stage_enum.value}' submitted via --force ({reason.strip()}) -> {status_val}"
            )
        else:
            self._presenter.step(f"Stage '{stage_enum.value}' -> {status_val}")
        return next_state

    def approve_stage(
        self,
        stage: Stage | str,
        *,
        run_id: str | None = None,
        reviewer: str = "",
        note: str = "",
    ) -> WorkItemState:
        """Approve a submitted stage and persist an ``ApprovalRecord``."""
        stage_enum = parse_stage(stage)
        state = self.get_run(run_id)
        next_state = StagePolicy.approve_stage(
            state,
            stage_enum,
            reviewer=reviewer,
            note=note,
        )
        self._store.save_state(next_state)
        self._presenter.step(
            f"Stage '{stage_enum.value}' -> {next_state.stages[stage_enum].status.value}"
        )
        return next_state

    def reject_stage(
        self,
        stage: Stage | str,
        *,
        reason: str,
        run_id: str | None = None,
    ) -> WorkItemState:
        """Reject ``stage`` back to ``IN_PROGRESS`` and mark downstream stages ``STALE``."""
        stage_enum = parse_stage(stage)
        state = self.get_run(run_id)
        next_state = StagePolicy.reject_stage(state, stage_enum, reason=reason)
        self._store.save_state(next_state)
        stale = [
            s.value
            for s, rec in next_state.stages.items()
            if rec.status == StageStatus.STALE
        ]
        stale_note = f" (marked stale: {', '.join(stale)})" if stale else ""
        self._presenter.warn(
            f"Stage '{stage_enum.value}' rejected: {reason.strip()}{stale_note}"
        )
        return next_state

    def _resolve_artifact_file(self, run_id: str, raw_path: str) -> Path:
        cand = Path(raw_path)
        if cand.is_absolute():
            return cand
        run_candidate = self._store.run_dir(run_id) / cand
        if run_candidate.exists():
            return run_candidate
        project_candidate = self._config.project_root / cand
        if project_candidate.exists():
            return project_candidate
        return run_candidate

    def _check_non_empty_artifact(
        self,
        state: WorkItemState,
        stage: Stage,
        *,
        artifact_path: str | None,
    ) -> tuple[str | None, str | None]:
        record = state.stages.get(stage, StageRecord(stage=stage))
        candidate = artifact_path or record.artifact_path or _STAGE_ARTIFACT_DEFAULTS.get(stage)
        if not candidate:
            return (None, f"Cannot submit stage '{stage.value}': no artifact path provided.")
        resolved = self._resolve_artifact_file(state.work_id, candidate)
        if not resolved.is_file():
            return (
                candidate,
                f"Cannot submit stage '{stage.value}': artifact file not found ({resolved}).",
            )
        content = resolved.read_text(encoding="utf-8", errors="replace")
        if not content.strip():
            return (
                candidate,
                f"Cannot submit stage '{stage.value}': artifact file is empty ({resolved}).",
            )
        return (candidate, None)

    def _validate_stage_submission(
        self,
        state: WorkItemState,
        stage: Stage,
        *,
        artifact_path: str | None,
    ) -> tuple[str | None, str | None]:
        record = state.stages.get(stage, StageRecord(stage=stage))
        if stage in {Stage.ANALYZE, Stage.PLAN}:
            return self._check_non_empty_artifact(state, stage, artifact_path=artifact_path)

        if stage == Stage.DEVELOP:
            if artifact_path is not None:
                return self._check_non_empty_artifact(state, stage, artifact_path=artifact_path)
            if record.status in {StageStatus.FAILED, StageStatus.STALE}:
                return (
                    None,
                    f"Cannot submit stage 'develop' from status '{record.status.value}' "
                    "without passing build evidence.",
                )
            latest_build = next(
                (ev for ev in reversed(record.evidences) if ev.kind == "build"),
                None,
            )
            if (
                latest_build is None
                or dict(latest_build.metadata).get("succeeded", "True").lower() != "true"
            ):
                return (
                    None,
                    "Cannot submit stage 'develop': latest build evidence is missing or did not succeed.",
                )
            return (record.artifact_path, None)

        if stage == Stage.TEST:
            if artifact_path is not None:
                return self._check_non_empty_artifact(state, stage, artifact_path=artifact_path)
            if record.status in {StageStatus.FAILED, StageStatus.STALE}:
                return (
                    None,
                    f"Cannot submit stage 'test' from status '{record.status.value}' "
                    "without passing verification evidence.",
                )
            latest_verify = None
            deploy_after_verify = False
            for ev in reversed(record.evidences):
                if ev.kind == "deploy":
                    deploy_after_verify = True
                    break
                if ev.kind == "verify":
                    latest_verify = ev
                    break
            if deploy_after_verify:
                return (
                    None,
                    "Cannot submit stage 'test': deploy occurred after the last verification; "
                    "run verification again.",
                )
            if (
                latest_verify is None
                or dict(latest_verify.metadata).get("passed", "True").lower() != "true"
            ):
                return (
                    None,
                    "Cannot submit stage 'test': no current passing verification evidence recorded.",
                )
            return (record.artifact_path, None)

        # Stage.REPORT
        try:
            StagePolicy.check_report_gate(state)
        except GateBlockedError as exc:
            return (artifact_path, str(exc))
        return self._check_non_empty_artifact(state, stage, artifact_path=artifact_path)


__all__ = ["WorkflowService"]
