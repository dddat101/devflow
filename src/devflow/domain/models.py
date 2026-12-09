"""Frozen domain models and deterministic schema v1 serialization."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from devflow.domain.exceptions import ConfigError


class EnvOptionValue(str):
    """Marker string subclass identifying an option value sourced from environment overrides."""


class Stage(str, Enum):
    """Ordered 5-stage workflow phases."""

    ANALYZE = "analyze"
    PLAN = "plan"
    DEVELOP = "develop"
    TEST = "test"
    REPORT = "report"


class StageStatus(str, Enum):
    """Lifecycle states for an individual workflow stage."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    PASSED = "passed"
    FAILED = "failed"
    STALE = "stale"
    SKIPPED = "skipped"


STAGE_ORDER: tuple[Stage, ...] = (
    Stage.ANALYZE,
    Stage.PLAN,
    Stage.DEVELOP,
    Stage.TEST,
    Stage.REPORT,
)


def downstream_stages(stage: Stage) -> tuple[Stage, ...]:
    """Return all stages strictly after ``stage`` in ``STAGE_ORDER``."""
    idx = STAGE_ORDER.index(stage)
    return STAGE_ORDER[idx + 1 :]


def _metadata_to_dict(pairs: tuple[tuple[str, str], ...]) -> dict[str, str]:
    return {str(k): str(v) for k, v in pairs}


def _metadata_from_dict(raw: Any) -> tuple[tuple[str, str], ...]:
    if not raw:
        return ()
    if not isinstance(raw, Mapping):
        raise ConfigError(f"Expected mapping for metadata, got {type(raw).__name__}")
    return tuple(sorted((str(k), str(v)) for k, v in raw.items()))


def _default_stages() -> dict[Stage, StageRecord]:
    return {stage: StageRecord(stage=stage) for stage in STAGE_ORDER}


@dataclass(frozen=True)
class ApprovalRecord:
    """Recorded human or policy approval for a stage."""

    stage: Stage
    reviewer: str = ""
    note: str = ""
    approved_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "reviewer": self.reviewer,
            "note": self.note,
            "approved_at": self.approved_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ApprovalRecord:
        return cls(
            stage=Stage(data["stage"]),
            reviewer=str(data.get("reviewer", "")),
            note=str(data.get("note", "")),
            approved_at=str(data.get("approved_at", "")),
        )


@dataclass(frozen=True)
class GateOverrideRecord:
    """Audit record produced when a blocked gate is explicitly forced."""

    stage: Stage
    reason: str
    blocked_stages: tuple[Stage, ...] = ()
    overridden_at: str = ""
    actor: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "reason": self.reason,
            "blocked_stages": [item.value for item in self.blocked_stages],
            "overridden_at": self.overridden_at,
            "actor": self.actor,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GateOverrideRecord:
        return cls(
            stage=Stage(data["stage"]),
            reason=str(data["reason"]),
            blocked_stages=tuple(Stage(item) for item in data.get("blocked_stages", ())),
            overridden_at=str(data.get("overridden_at", "")),
            actor=str(data.get("actor", "")),
        )


@dataclass(frozen=True)
class EvidenceRef:
    """Immutable reference to execution or verification evidence."""

    kind: str
    summary: str = ""
    path: str | None = None
    digest: str = ""
    recorded_at: str = ""
    metadata: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "summary": self.summary,
            "path": self.path,
            "digest": self.digest,
            "recorded_at": self.recorded_at,
            "metadata": _metadata_to_dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceRef:
        raw_path = data.get("path")
        return cls(
            kind=str(data["kind"]),
            summary=str(data.get("summary", "")),
            path=str(raw_path) if raw_path is not None else None,
            digest=str(data.get("digest", "")),
            recorded_at=str(data.get("recorded_at", "")),
            metadata=_metadata_from_dict(data.get("metadata")),
        )


@dataclass(frozen=True)
class StageRecord:
    """State snapshot for a single workflow stage."""

    stage: Stage
    status: StageStatus = StageStatus.PENDING
    artifact_path: str | None = None
    note: str = ""
    updated_at: str = ""
    evidences: tuple[EvidenceRef, ...] = ()
    approvals: tuple[ApprovalRecord, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "status": self.status.value,
            "artifact_path": self.artifact_path,
            "note": self.note,
            "updated_at": self.updated_at,
            "evidences": [item.to_dict() for item in self.evidences],
            "approvals": [item.to_dict() for item in self.approvals],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StageRecord:
        raw_artifact = data.get("artifact_path")
        return cls(
            stage=Stage(data["stage"]),
            status=StageStatus(data.get("status", StageStatus.PENDING.value)),
            artifact_path=str(raw_artifact) if raw_artifact is not None else None,
            note=str(data.get("note", "")),
            updated_at=str(data.get("updated_at", "")),
            evidences=tuple(EvidenceRef.from_dict(item) for item in data.get("evidences", ())),
            approvals=tuple(ApprovalRecord.from_dict(item) for item in data.get("approvals", ())),
        )


@dataclass(frozen=True)
class WorkItemState:
    """Top-level persisted state of a work item across all five stages."""

    work_id: str
    title: str = ""
    profile: str = ""
    created_at: str = ""
    updated_at: str = ""
    stages: dict[Stage, StageRecord] = field(default_factory=_default_stages)
    overrides: tuple[GateOverrideRecord, ...] = ()
    metadata: tuple[tuple[str, str], ...] = ()
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        ordered_stages = {
            stage.value: self.stages[stage].to_dict()
            for stage in STAGE_ORDER
            if stage in self.stages
        }
        return {
            "schema_version": self.schema_version,
            "work_id": self.work_id,
            "title": self.title,
            "profile": self.profile,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "stages": ordered_stages,
            "overrides": [item.to_dict() for item in self.overrides],
            "metadata": _metadata_to_dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkItemState:
        schema_version = int(data.get("schema_version", 1))
        if schema_version != 1:
            raise ConfigError(f"Unsupported WorkItemState schema_version: {schema_version!r}")

        raw_stages = data.get("stages", {})
        if not isinstance(raw_stages, Mapping):
            raise ConfigError("Expected 'stages' mapping in WorkItemState payload")

        parsed_stages: dict[Stage, StageRecord] = {}
        for stage in STAGE_ORDER:
            if stage.value in raw_stages:
                parsed_stages[stage] = StageRecord.from_dict(raw_stages[stage.value])
            else:
                parsed_stages[stage] = StageRecord(stage=stage)

        return cls(
            work_id=str(data["work_id"]),
            title=str(data.get("title", "")),
            profile=str(data.get("profile", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            stages=parsed_stages,
            overrides=tuple(
                GateOverrideRecord.from_dict(item) for item in data.get("overrides", ())
            ),
            metadata=_metadata_from_dict(data.get("metadata")),
            schema_version=schema_version,
        )


@dataclass(frozen=True)
class SourceStatus:
    """Repository or source workspace inspection snapshot."""

    name: str
    path: str = ""
    branch: str = ""
    head_sha: str = ""
    dirty: bool = False
    ahead: int = 0
    behind: int = 0
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "dirty": self.dirty,
            "ahead": self.ahead,
            "behind": self.behind,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SourceStatus:
        return cls(
            name=str(data["name"]),
            path=str(data.get("path", "")),
            branch=str(data.get("branch", "")),
            head_sha=str(data.get("head_sha", "")),
            dirty=bool(data.get("dirty", False)),
            ahead=int(data.get("ahead", 0)),
            behind=int(data.get("behind", 0)),
            summary=str(data.get("summary", "")),
        )


@dataclass(frozen=True)
class GitCommandResult:
    """Outcome of executing a git command against a local or remote repository."""

    command: tuple[str, ...] = ()
    args: tuple[str, ...] = ()
    target: str = "local"
    host: str = ""
    cwd: str = ""
    remote: bool = False
    returncode: int = 0
    succeeded: bool = True
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "args": list(self.args),
            "target": self.target,
            "host": self.host,
            "cwd": self.cwd,
            "remote": self.remote,
            "returncode": self.returncode,
            "succeeded": self.succeeded,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_seconds": self.duration_seconds,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GitCommandResult:
        returncode = int(data.get("returncode", 0))
        return cls(
            command=tuple(str(item) for item in data.get("command", ())),
            args=tuple(str(item) for item in data.get("args", ())),
            target=str(data.get("target", "local")),
            host=str(data.get("host", "")),
            cwd=str(data.get("cwd", "")),
            remote=bool(data.get("remote", False)),
            returncode=returncode,
            succeeded=bool(data.get("succeeded", returncode == 0)),
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            duration_seconds=float(data.get("duration_seconds", 0.0)),
        )


@dataclass(frozen=True)
class TriageFinding:
    """Structured finding collected during the analyze stage."""

    source: str
    severity: str = "info"
    title: str = ""
    detail: str = ""
    path: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "path": self.path,
            "line": self.line,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TriageFinding:
        raw_path = data.get("path")
        raw_line = data.get("line")
        return cls(
            source=str(data["source"]),
            severity=str(data.get("severity", "info")),
            title=str(data.get("title", "")),
            detail=str(data.get("detail", "")),
            path=str(raw_path) if raw_path is not None else None,
            line=int(raw_line) if raw_line is not None else None,
        )


@dataclass(frozen=True)
class BuildResult:
    """Outcome of a build execution step."""

    target: str = ""
    succeeded: bool = True
    duration_seconds: float = 0.0
    artifacts: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    summary: str = ""
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "succeeded": self.succeeded,
            "duration_seconds": self.duration_seconds,
            "artifacts": list(self.artifacts),
            "command": list(self.command),
            "summary": self.summary,
            "log_path": self.log_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BuildResult:
        raw_log = data.get("log_path")
        return cls(
            target=str(data.get("target", "")),
            succeeded=bool(data.get("succeeded", True)),
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            artifacts=tuple(str(item) for item in data.get("artifacts", ())),
            command=tuple(str(item) for item in data.get("command", ())),
            summary=str(data.get("summary", "")),
            log_path=str(raw_log) if raw_log is not None else None,
        )


@dataclass(frozen=True)
class DeployResult:
    """Outcome of a deploy execution step."""

    target: str = ""
    host: str = ""
    succeeded: bool = True
    duration_seconds: float = 0.0
    deployed_paths: tuple[str, ...] = ()
    summary: str = ""
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "host": self.host,
            "succeeded": self.succeeded,
            "duration_seconds": self.duration_seconds,
            "deployed_paths": list(self.deployed_paths),
            "summary": self.summary,
            "log_path": self.log_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeployResult:
        raw_log = data.get("log_path")
        return cls(
            target=str(data.get("target", "")),
            host=str(data.get("host", "")),
            succeeded=bool(data.get("succeeded", True)),
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            deployed_paths=tuple(str(item) for item in data.get("deployed_paths", ())),
            summary=str(data.get("summary", "")),
            log_path=str(raw_log) if raw_log is not None else None,
        )


@dataclass(frozen=True)
class VerifyResult:
    """Outcome of a verification suite execution."""

    suite: str = ""
    passed: bool = True
    total: int = 0
    failed: int = 0
    skipped: int = 0
    duration_seconds: float = 0.0
    summary: str = ""
    report_path: str | None = None
    failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "passed": self.passed,
            "total": self.total,
            "failed": self.failed,
            "skipped": self.skipped,
            "duration_seconds": self.duration_seconds,
            "summary": self.summary,
            "report_path": self.report_path,
            "failures": list(self.failures),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerifyResult:
        raw_report = data.get("report_path")
        return cls(
            suite=str(data.get("suite", "")),
            passed=bool(data.get("passed", True)),
            total=int(data.get("total", 0)),
            failed=int(data.get("failed", 0)),
            skipped=int(data.get("skipped", 0)),
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            summary=str(data.get("summary", "")),
            report_path=str(raw_report) if raw_report is not None else None,
            failures=tuple(str(item) for item in data.get("failures", ())),
        )


@dataclass(frozen=True)
class AcceptanceReport:
    """Final aggregated report produced in the report stage."""

    work_id: str
    title: str = ""
    profile: str = ""
    generated_at: str = ""
    overall_passed: bool = False
    stages: tuple[StageRecord, ...] = ()
    overrides: tuple[GateOverrideRecord, ...] = ()
    verifications: tuple[VerifyResult, ...] = ()
    summary: str = ""
    markdown_path: str | None = None
    json_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_id": self.work_id,
            "title": self.title,
            "profile": self.profile,
            "generated_at": self.generated_at,
            "overall_passed": self.overall_passed,
            "stages": [item.to_dict() for item in self.stages],
            "overrides": [item.to_dict() for item in self.overrides],
            "verifications": [item.to_dict() for item in self.verifications],
            "summary": self.summary,
            "markdown_path": self.markdown_path,
            "json_path": self.json_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AcceptanceReport:
        raw_md = data.get("markdown_path")
        raw_json = data.get("json_path")
        return cls(
            work_id=str(data["work_id"]),
            title=str(data.get("title", "")),
            profile=str(data.get("profile", "")),
            generated_at=str(data.get("generated_at", "")),
            overall_passed=bool(data.get("overall_passed", False)),
            stages=tuple(StageRecord.from_dict(item) for item in data.get("stages", ())),
            overrides=tuple(
                GateOverrideRecord.from_dict(item) for item in data.get("overrides", ())
            ),
            verifications=tuple(
                VerifyResult.from_dict(item) for item in data.get("verifications", ())
            ),
            summary=str(data.get("summary", "")),
            markdown_path=str(raw_md) if raw_md is not None else None,
            json_path=str(raw_json) if raw_json is not None else None,
        )


__all__ = [
    "STAGE_ORDER",
    "AcceptanceReport",
    "ApprovalRecord",
    "BuildResult",
    "DeployResult",
    "EnvOptionValue",
    "EvidenceRef",
    "GateOverrideRecord",
    "GitCommandResult",
    "SourceStatus",
    "Stage",
    "StageRecord",
    "StageStatus",
    "TriageFinding",
    "VerifyResult",
    "WorkItemState",
    "downstream_stages",
]
