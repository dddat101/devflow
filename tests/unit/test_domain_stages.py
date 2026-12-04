"""Unit tests for devflow domain exceptions, models, and 5-stage policy."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError

import pytest

from devflow.domain.exceptions import (
    CommandError,
    ConfigError,
    ConnectivityError,
    DevflowError,
    ExecutionError,
    ExitCode,
    GateBlockedError,
    PrivilegeError,
)
from devflow.domain.models import (
    AcceptanceReport,
    ApprovalRecord,
    BuildResult,
    DeployResult,
    EvidenceRef,
    GateOverrideRecord,
    SourceStatus,
    StageRecord,
    TriageFinding,
    VerifyResult,
    WorkItemState,
)
from devflow.domain.stages import (
    STAGE_ORDER,
    Stage,
    StagePolicy,
    StageStatus,
    downstream_stages,
)


def test_exception_exit_codes_match_spec() -> None:
    assert ExitCode.SUCCESS == 0
    assert ExitCode.EXECUTION_ERROR == 1
    assert ExitCode.CONFIG_OR_PRIVILEGE_ERROR == 2
    assert ExitCode.GATE_BLOCKED == 3
    assert ExitCode.CONNECTIVITY_ERROR == 4

    assert DevflowError.exit_code == 1
    assert ExecutionError.exit_code == 1
    assert ConfigError.exit_code == 2
    assert PrivilegeError.exit_code == 2
    assert GateBlockedError.exit_code == 3
    assert ConnectivityError.exit_code == 4

    assert ExecutionError.error_kind == "execution"
    assert ConfigError.error_kind == "config"
    assert PrivilegeError.error_kind == "privilege"
    assert GateBlockedError.error_kind == "gate_blocked"
    assert ConnectivityError.error_kind == "connectivity"

    cmd_err = CommandError(
        "build failed",
        argv=("make", "all"),
        returncode=2,
        stdout="compiling...",
        stderr="error: missing symbol",
    )
    assert isinstance(cmd_err, ExecutionError)
    assert isinstance(cmd_err, DevflowError)
    assert cmd_err.exit_code == 1
    assert cmd_err.argv == ("make", "all")
    assert cmd_err.returncode == 2
    assert cmd_err.stdout == "compiling..."
    assert cmd_err.stderr == "error: missing symbol"


def test_stage_order_and_downstream_stages() -> None:
    assert STAGE_ORDER == (
        Stage.ANALYZE,
        Stage.PLAN,
        Stage.DEVELOP,
        Stage.TEST,
        Stage.REPORT,
    )
    assert downstream_stages(Stage.ANALYZE) == (
        Stage.PLAN,
        Stage.DEVELOP,
        Stage.TEST,
        Stage.REPORT,
    )
    assert downstream_stages(Stage.PLAN) == (
        Stage.DEVELOP,
        Stage.TEST,
        Stage.REPORT,
    )
    assert downstream_stages(Stage.REPORT) == ()


def test_stage_submit_transitions_to_awaiting_approval_or_passed() -> None:
    state = WorkItemState(work_id="WI-101", title="Add retry policy")
    state = StagePolicy.start_stage(
        state, Stage.ANALYZE, now_iso="2026-12-04T00:00:00+00:00"
    )
    assert state.stages[Stage.ANALYZE].status == StageStatus.IN_PROGRESS

    submitted_analyze = StagePolicy.submit_stage(
        state,
        Stage.ANALYZE,
        require_approval=(Stage.ANALYZE, Stage.PLAN),
        artifact_path="artifacts/analyze.md",
        note="root cause identified",
        now_iso="2026-12-04T00:05:00+00:00",
    )
    assert (
        submitted_analyze.stages[Stage.ANALYZE].status
        == StageStatus.AWAITING_APPROVAL
    )
    assert submitted_analyze.stages[Stage.ANALYZE].artifact_path == "artifacts/analyze.md"
    assert state.stages[Stage.ANALYZE].status == StageStatus.IN_PROGRESS

    approved = StagePolicy.approve_stage(
        submitted_analyze,
        Stage.ANALYZE,
        reviewer="reviewer-1",
        note="looks solid",
        now_iso="2026-12-04T00:06:00+00:00",
    )
    assert approved.stages[Stage.ANALYZE].status == StageStatus.APPROVED
    assert len(approved.stages[Stage.ANALYZE].approvals) == 1
    assert approved.stages[Stage.ANALYZE].approvals[0].reviewer == "reviewer-1"

    submitted_develop = StagePolicy.submit_stage(
        approved,
        Stage.DEVELOP,
        require_approval=(Stage.ANALYZE, Stage.PLAN),
        artifact_path="artifacts/develop.diff",
        now_iso="2026-12-04T00:10:00+00:00",
    )
    assert submitted_develop.stages[Stage.DEVELOP].status == StageStatus.PASSED


def test_stage_reject_and_new_build_mark_downstream_stages_stale() -> None:
    state = WorkItemState(work_id="WI-102")
    state = StagePolicy.submit_stage(
        state,
        Stage.ANALYZE,
        require_approval=(Stage.ANALYZE, Stage.PLAN),
        now_iso="2026-12-04T01:00:00+00:00",
    )
    state = StagePolicy.approve_stage(
        state, Stage.ANALYZE, reviewer="lead", now_iso="2026-12-04T01:01:00+00:00"
    )
    state = StagePolicy.submit_stage(
        state,
        Stage.PLAN,
        require_approval=(Stage.ANALYZE, Stage.PLAN),
        now_iso="2026-12-04T01:02:00+00:00",
    )
    state = StagePolicy.approve_stage(
        state, Stage.PLAN, reviewer="lead", now_iso="2026-12-04T01:03:00+00:00"
    )
    state = StagePolicy.submit_stage(
        state,
        Stage.DEVELOP,
        require_approval=(),
        now_iso="2026-12-04T01:04:00+00:00",
    )
    state = StagePolicy.record_execution_evidence(
        state,
        Stage.TEST,
        evidence=EvidenceRef(kind="verify", summary="12 passed"),
        passed=True,
        now_iso="2026-12-04T01:05:00+00:00",
    )
    state = StagePolicy.submit_stage(
        state,
        Stage.REPORT,
        require_approval=(),
        now_iso="2026-12-04T01:06:00+00:00",
    )

    rejected = StagePolicy.reject_stage(
        state,
        Stage.PLAN,
        reason="missing rollback plan",
        now_iso="2026-12-04T01:10:00+00:00",
    )
    assert rejected.stages[Stage.ANALYZE].status == StageStatus.APPROVED
    assert rejected.stages[Stage.PLAN].status == StageStatus.IN_PROGRESS
    assert rejected.stages[Stage.PLAN].note == "missing rollback plan"
    assert rejected.stages[Stage.DEVELOP].status == StageStatus.STALE
    assert rejected.stages[Stage.TEST].status == StageStatus.STALE
    assert rejected.stages[Stage.REPORT].status == StageStatus.STALE

    # Re-approve plan, pass develop & test & report, then record a new develop build
    rebuilt = StagePolicy.submit_stage(
        rejected, Stage.PLAN, require_approval=(Stage.PLAN,), now_iso="2026-12-04T01:15:00+00:00"
    )
    rebuilt = StagePolicy.approve_stage(
        rebuilt, Stage.PLAN, reviewer="lead", now_iso="2026-12-04T01:16:00+00:00"
    )
    rebuilt = StagePolicy.record_execution_evidence(
        rebuilt,
        Stage.DEVELOP,
        evidence=EvidenceRef(kind="build", summary="build-1"),
        passed=True,
        now_iso="2026-12-04T01:17:00+00:00",
    )
    rebuilt = StagePolicy.record_execution_evidence(
        rebuilt,
        Stage.TEST,
        evidence=EvidenceRef(kind="verify", summary="verify-1"),
        passed=True,
        now_iso="2026-12-04T01:18:00+00:00",
    )
    rebuilt = StagePolicy.submit_stage(
        rebuilt, Stage.REPORT, require_approval=(), now_iso="2026-12-04T01:19:00+00:00"
    )

    after_new_build = StagePolicy.record_execution_evidence(
        rebuilt,
        Stage.DEVELOP,
        evidence=EvidenceRef(kind="build", summary="build-2"),
        passed=True,
        invalidate_downstream=True,
        now_iso="2026-12-04T01:25:00+00:00",
    )
    assert after_new_build.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert len(after_new_build.stages[Stage.DEVELOP].evidences) == 2
    assert after_new_build.stages[Stage.TEST].status == StageStatus.STALE
    assert after_new_build.stages[Stage.REPORT].status == StageStatus.STALE


def test_record_execution_evidence_never_blocks_on_upstream_and_handles_failure() -> None:
    fresh = WorkItemState(work_id="WI-103")
    # ANALYZE and PLAN are still PENDING; recording DEVELOP or TEST evidence must succeed
    after_fail = StagePolicy.record_execution_evidence(
        fresh,
        Stage.TEST,
        evidence=EvidenceRef(kind="verify", summary="2 failed", path="logs/test.log"),
        passed=False,
        now_iso="2026-12-04T02:00:00+00:00",
    )
    assert after_fail.stages[Stage.ANALYZE].status == StageStatus.PENDING
    assert after_fail.stages[Stage.TEST].status == StageStatus.FAILED
    assert after_fail.stages[Stage.TEST].evidences[0].path == "logs/test.log"


def test_report_gate_blocks_on_stale_or_failed_unless_forced() -> None:
    state = WorkItemState(work_id="WI-104")
    state = StagePolicy.submit_stage(state, Stage.ANALYZE, require_approval=())
    state = StagePolicy.submit_stage(state, Stage.PLAN, require_approval=())
    state = StagePolicy.submit_stage(state, Stage.DEVELOP, require_approval=())
    state = StagePolicy.record_execution_evidence(
        state,
        Stage.TEST,
        evidence=EvidenceRef(kind="verify", summary="all passed"),
        passed=True,
    )
    # Gate passes cleanly when all required stages are PASSED/APPROVED/SKIPPED
    assert StagePolicy.check_report_gate(state) is None

    # Make TEST STALE via a new develop build
    stale_state = StagePolicy.record_execution_evidence(
        state,
        Stage.DEVELOP,
        evidence=EvidenceRef(kind="build", summary="rebuild"),
        passed=True,
        invalidate_downstream=True,
    )
    assert stale_state.stages[Stage.TEST].status == StageStatus.STALE

    with pytest.raises(GateBlockedError):
        StagePolicy.check_report_gate(stale_state)

    # Forcing without a non-empty reason must still raise GateBlockedError
    with pytest.raises(GateBlockedError):
        StagePolicy.check_report_gate(stale_state, force=True, reason="   ")

    override = StagePolicy.check_report_gate(
        stale_state,
        force=True,
        reason="hotfix",
        actor="release-mgr",
        now_iso="2026-12-04T03:00:00+00:00",
    )
    assert isinstance(override, GateOverrideRecord)
    assert override.stage == Stage.REPORT
    assert override.reason == "hotfix"
    assert Stage.TEST in override.blocked_stages
    assert override.actor == "release-mgr"

    # FAILED stage also blocks unless forced
    failed_state = StagePolicy.record_execution_evidence(
        state,
        Stage.TEST,
        evidence=EvidenceRef(kind="verify", summary="1 failed"),
        passed=False,
    )
    with pytest.raises(GateBlockedError):
        StagePolicy.check_report_gate(failed_state)


def test_work_item_state_roundtrip_json_schema_v1() -> None:
    state = WorkItemState(
        work_id="WI-200",
        title="Verify roundtrip",
        profile="default-lab",
        created_at="2026-12-04T00:00:00+00:00",
    )
    state = StagePolicy.submit_stage(
        state,
        Stage.ANALYZE,
        require_approval=(Stage.ANALYZE,),
        artifact_path="analyze.md",
        note="initial triage",
        now_iso="2026-12-04T00:05:00+00:00",
    )
    state = StagePolicy.approve_stage(
        state,
        Stage.ANALYZE,
        reviewer="alice",
        note="approved",
        now_iso="2026-12-04T00:06:00+00:00",
    )
    state = StagePolicy.record_execution_evidence(
        state,
        Stage.DEVELOP,
        evidence=EvidenceRef(
            kind="build",
            summary="built target",
            path="out/app.bin",
            digest="sha256:abc123",
            recorded_at="2026-12-04T00:10:00+00:00",
            metadata=(("arch", "x86_64"), ("profile", "release")),
        ),
        passed=True,
        now_iso="2026-12-04T00:10:00+00:00",
    )

    payload = state.to_dict()
    assert payload["schema_version"] == 1
    encoded = json.dumps(payload, sort_keys=True)
    decoded = json.loads(encoded)
    restored = WorkItemState.from_dict(decoded)
    assert restored == state

    # Verify frozen immutability
    with pytest.raises(FrozenInstanceError):
        state.title = "mutated"  # type: ignore[misc]


def test_supporting_domain_models_are_frozen_and_serializable() -> None:
    src = SourceStatus(name="main-repo", path="/repo", branch="main", head_sha="deadbeef", dirty=False)
    finding = TriageFinding(source="git", severity="warning", title="Unpushed commits", path="README.md", line=10)
    build = BuildResult(target="agent", succeeded=True, duration_seconds=1.5, artifacts=("dist/agent",))
    deploy = DeployResult(target="lab-node", host="192.0.2.10", succeeded=True, deployed_paths=("/opt/agent",))
    verify = VerifyResult(suite="smoke", passed=True, total=5, failed=0, skipped=0, summary="5/5 passed")
    report = AcceptanceReport(
        work_id="WI-200",
        title="Verify roundtrip",
        profile="default-lab",
        generated_at="2026-12-04T00:20:00+00:00",
        overall_passed=True,
        stages=(StageRecord(stage=Stage.ANALYZE, status=StageStatus.APPROVED),),
        overrides=(),
        verifications=(verify,),
        summary="Ready for merge",
    )

    assert SourceStatus.from_dict(src.to_dict()) == src
    assert TriageFinding.from_dict(finding.to_dict()) == finding
    assert BuildResult.from_dict(build.to_dict()) == build
    assert DeployResult.from_dict(deploy.to_dict()) == deploy
    assert VerifyResult.from_dict(verify.to_dict()) == verify
    assert AcceptanceReport.from_dict(report.to_dict()) == report
    assert verify.suite == "smoke"

    with pytest.raises(FrozenInstanceError):
        verify.passed = False  # type: ignore[misc]
