"""Pure 5-stage workflow transition and gate policy."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timezone

from devflow.domain.exceptions import GateBlockedError
from devflow.domain.models import (
    STAGE_ORDER,
    ApprovalRecord,
    EvidenceRef,
    GateOverrideRecord,
    Stage,
    StageRecord,
    StageStatus,
    WorkItemState,
    downstream_stages,
)

_INVALIDATABLE_STATUSES: frozenset[StageStatus] = frozenset(
    {
        StageStatus.AWAITING_APPROVAL,
        StageStatus.APPROVED,
        StageStatus.PASSED,
    }
)

_SATISFIED_STATUSES: frozenset[StageStatus] = frozenset(
    {
        StageStatus.APPROVED,
        StageStatus.PASSED,
        StageStatus.SKIPPED,
    }
)

_APPROVABLE_STATUSES: frozenset[StageStatus] = frozenset(
    {
        StageStatus.AWAITING_APPROVAL,
        StageStatus.PASSED,
        StageStatus.APPROVED,
    }
)

_DEFAULT_REQUIRED_BEFORE_REPORT: tuple[Stage, ...] = (
    Stage.ANALYZE,
    Stage.PLAN,
    Stage.DEVELOP,
    Stage.TEST,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _mark_downstream_stale(
    stages: dict[Stage, StageRecord],
    source_stage: Stage,
    timestamp: str,
) -> dict[Stage, StageRecord]:
    updated = dict(stages)
    for ds in downstream_stages(source_stage):
        current = updated.get(ds)
        if current is not None and current.status in _INVALIDATABLE_STATUSES:
            updated[ds] = replace(
                current,
                status=StageStatus.STALE,
                updated_at=timestamp,
            )
    return updated


class StagePolicy:
    """Pure state-machine policy for transitioning a ``WorkItemState``."""

    @staticmethod
    def start_stage(
        state: WorkItemState,
        stage: Stage,
        *,
        note: str = "",
        now_iso: str | None = None,
    ) -> WorkItemState:
        """Mark ``stage`` as ``IN_PROGRESS`` without altering downstream stages."""
        ts = now_iso or _utc_now_iso()
        current = state.stages.get(stage, StageRecord(stage=stage))
        next_record = replace(
            current,
            status=StageStatus.IN_PROGRESS,
            note=note if note else current.note,
            updated_at=ts,
        )
        next_stages = {**state.stages, stage: next_record}
        return replace(state, stages=next_stages, updated_at=ts)

    @staticmethod
    def submit_stage(
        state: WorkItemState,
        stage: Stage,
        *,
        require_approval: Iterable[Stage] = (),
        artifact_path: str | None = None,
        note: str = "",
        force: bool = False,
        reason: str = "",
        now_iso: str | None = None,
    ) -> WorkItemState:
        """Submit ``stage`` for approval or mark ``PASSED`` when approval is not required."""
        ts = now_iso or _utc_now_iso()
        require_set = frozenset(require_approval)
        overrides = state.overrides

        if stage in require_set:
            if force:
                if not reason.strip():
                    raise GateBlockedError(
                        "Forcing stage submission requires a non-empty reason."
                    )
                next_status = StageStatus.PASSED
                overrides = (
                    *overrides,
                    GateOverrideRecord(
                        stage=stage,
                        reason=reason.strip(),
                        blocked_stages=(stage,),
                        overridden_at=ts,
                    ),
                )
            else:
                next_status = StageStatus.AWAITING_APPROVAL
        else:
            next_status = StageStatus.PASSED

        current = state.stages.get(stage, StageRecord(stage=stage))
        next_record = replace(
            current,
            status=next_status,
            artifact_path=artifact_path if artifact_path is not None else current.artifact_path,
            note=note if note else current.note,
            updated_at=ts,
        )
        next_stages = {**state.stages, stage: next_record}
        return replace(state, stages=next_stages, overrides=overrides, updated_at=ts)

    @staticmethod
    def approve_stage(
        state: WorkItemState,
        stage: Stage,
        *,
        reviewer: str = "",
        note: str = "",
        now_iso: str | None = None,
    ) -> WorkItemState:
        """Approve a submitted stage and append an ``ApprovalRecord``."""
        ts = now_iso or _utc_now_iso()
        current = state.stages.get(stage, StageRecord(stage=stage))
        if current.status not in _APPROVABLE_STATUSES:
            raise GateBlockedError(
                f"Cannot approve stage '{stage.value}' from status '{current.status.value}'."
            )

        approval = ApprovalRecord(
            stage=stage,
            reviewer=reviewer,
            note=note,
            approved_at=ts,
        )
        next_record = replace(
            current,
            status=StageStatus.APPROVED,
            note=note if note else current.note,
            updated_at=ts,
            approvals=(*current.approvals, approval),
        )
        next_stages = {**state.stages, stage: next_record}
        return replace(state, stages=next_stages, updated_at=ts)

    @staticmethod
    def reject_stage(
        state: WorkItemState,
        stage: Stage,
        *,
        reason: str,
        now_iso: str | None = None,
    ) -> WorkItemState:
        """Reject ``stage`` back to ``IN_PROGRESS`` and mark downstream stages ``STALE``."""
        if not reason.strip():
            raise GateBlockedError("Rejecting a stage requires a non-empty reason.")

        ts = now_iso or _utc_now_iso()
        current = state.stages.get(stage, StageRecord(stage=stage))
        next_record = replace(
            current,
            status=StageStatus.IN_PROGRESS,
            note=reason.strip(),
            updated_at=ts,
        )
        next_stages = {**state.stages, stage: next_record}
        next_stages = _mark_downstream_stale(next_stages, stage, ts)
        return replace(state, stages=next_stages, updated_at=ts)

    @staticmethod
    def record_execution_evidence(
        state: WorkItemState,
        stage: Stage,
        *,
        evidence: EvidenceRef,
        passed: bool,
        invalidate_downstream: bool = False,
        note: str = "",
        now_iso: str | None = None,
    ) -> WorkItemState:
        """Record execution evidence on ``stage`` without blocking on upstream gates."""
        ts = now_iso or _utc_now_iso()
        current = state.stages.get(stage, StageRecord(stage=stage))
        next_status = StageStatus.PASSED if passed else StageStatus.FAILED
        next_record = replace(
            current,
            status=next_status,
            note=note if note else current.note,
            updated_at=ts,
            evidences=(*current.evidences, evidence),
        )
        next_stages = {**state.stages, stage: next_record}
        if invalidate_downstream:
            next_stages = _mark_downstream_stale(next_stages, stage, ts)
        return replace(state, stages=next_stages, updated_at=ts)

    @staticmethod
    def check_report_gate(
        state: WorkItemState,
        *,
        required_stages: Iterable[Stage] = _DEFAULT_REQUIRED_BEFORE_REPORT,
        force: bool = False,
        reason: str = "",
        actor: str = "",
        now_iso: str | None = None,
    ) -> GateOverrideRecord | None:
        """Verify upstream stages before reporting; raise ``GateBlockedError`` if blocked."""
        blocked: list[Stage] = []
        details: list[str] = []
        for stage in required_stages:
            record = state.stages.get(stage)
            if record is None or record.status not in _SATISFIED_STATUSES:
                blocked.append(stage)
                status_label = record.status.value if record is not None else "missing"
                details.append(f"{stage.value}={status_label}")

        if not blocked:
            return None

        if not force:
            raise GateBlockedError(
                f"Report gate blocked by stages: {', '.join(details)}"
            )

        if not reason.strip():
            raise GateBlockedError(
                "Forcing the report gate requires a non-empty reason."
            )

        ts = now_iso or _utc_now_iso()
        return GateOverrideRecord(
            stage=Stage.REPORT,
            reason=reason.strip(),
            blocked_stages=tuple(blocked),
            overridden_at=ts,
            actor=actor,
        )


__all__ = [
    "STAGE_ORDER",
    "Stage",
    "StagePolicy",
    "StageStatus",
    "downstream_stages",
]
