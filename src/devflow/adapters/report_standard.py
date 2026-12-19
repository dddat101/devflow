"""Standard Markdown and JSON acceptance report renderer."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_str_tuple,
)
from devflow.domain.exceptions import ConfigError
from devflow.domain.models import AcceptanceReport, EvidenceRef, StageRecord
from devflow.domain.stages import STAGE_ORDER

_ALLOWED_REPORT_OPTIONS: frozenset[str] = frozenset({"formats"})
_VALID_FORMATS: frozenset[str] = frozenset({"markdown", "json"})


def _md_cell(value: Any) -> str:
    text = str(value) if value is not None else ""
    return text.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _validate_formats(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ("markdown", "json")
    raw_items = require_str_tuple(
        raw,
        field="report.standard.options.formats",
        allow_empty_item=False,
    )
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_items):
        if item not in _VALID_FORMATS:
            raise ConfigError(
                f"Invalid report format {item!r} at 'report.standard.options.formats[{idx}]'; "
                f"expected subset of {sorted(_VALID_FORMATS)}."
            )
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    if not cleaned:
        raise ConfigError("'report.standard.options.formats' must contain at least one format.")
    return tuple(cleaned)


@dataclass(frozen=True)
class StandardReportOptions:
    """Validated options for ``StandardReportRenderer``."""

    formats: tuple[str, ...] = ("markdown", "json")


class StandardReportRenderer:
    """``ReportRenderer`` rendering ``AcceptanceReport`` to Markdown and JSON."""

    name: str = "standard"

    def __init__(
        self,
        options: Mapping[str, Any] | StandardReportOptions | None = None,
    ) -> None:
        if isinstance(options, StandardReportOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = StandardReportOptions()

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> StandardReportOptions:
        """Strictly validate ``report.standard`` options."""
        data = ensure_options_mapping(raw_options, context="report.standard.options")
        reject_unknown_keys(
            data, _ALLOWED_REPORT_OPTIONS, context="report.standard.options"
        )
        formats = _validate_formats(data.get("formats"))
        return StandardReportOptions(formats=formats)

    def _resolve_options(
        self, options: Mapping[str, Any] | StandardReportOptions | None
    ) -> StandardReportOptions:
        if options is None:
            return self.options
        if isinstance(options, StandardReportOptions):
            return options
        return self.validate_options(options)

    def render(
        self,
        report: AcceptanceReport,
        options: Mapping[str, Any] | StandardReportOptions | None = None,
        *,
        fmt: str | None = None,
        evidence_summary: Mapping[str, Any] | None = None,
    ) -> str:
        """Render ``report`` to Markdown (default) or JSON according to options/format."""
        opts = self._resolve_options(options)
        target_fmt = fmt if fmt is not None else (
            "json" if opts.formats == ("json",) else "markdown"
        )
        if target_fmt == "json":
            return self.render_json(report, evidence_summary=evidence_summary)
        if target_fmt in {"markdown", "md"}:
            return self.render_markdown(report, evidence_summary=evidence_summary)
        raise ConfigError(f"Unsupported render format: {target_fmt!r}")

    def render_json(
        self,
        report: AcceptanceReport,
        *,
        evidence_summary: Mapping[str, Any] | None = None,
        metrics: Mapping[str, Any] | None = None,
    ) -> str:
        """Render ``AcceptanceReport`` as schema-versioned deterministic JSON."""
        payload: dict[str, Any] = {
            "schema_version": 1,
            **report.to_dict(),
        }
        if evidence_summary is not None:
            payload["evidence"] = dict(evidence_summary)
        if metrics is not None:
            payload["metrics"] = dict(metrics)
        return json.dumps(payload, indent=2, sort_keys=True) + "\n"

    def render_markdown(
        self,
        report: AcceptanceReport,
        *,
        evidence_summary: Mapping[str, Any] | None = None,
        metrics: Mapping[str, Any] | None = None,
    ) -> str:
        """Render ``AcceptanceReport`` as clean ASCII Markdown."""
        lines: list[str] = []
        heading = report.title or report.work_id
        verdict = "PASS" if report.overall_passed else "FAIL"

        lines.append(f"# Acceptance Report: {_md_cell(heading)}")
        lines.append("")
        lines.append(f"- Work ID: `{_md_cell(report.work_id)}`")
        lines.append(f"- Profile: `{_md_cell(report.profile or 'default')}`")
        lines.append(f"- Generated At: `{_md_cell(report.generated_at or 'unknown')}`")
        lines.append(f"- Verdict: **{verdict}**")
        if report.markdown_path:
            lines.append(f"- Markdown Path: `{_md_cell(report.markdown_path)}`")
        if report.json_path:
            lines.append(f"- JSON Path: `{_md_cell(report.json_path)}`")
        lines.append("")

        if report.overrides:
            lines.append("## Gate Override Warnings")
            lines.append("")
            lines.append(
                "**WARNING:** One or more workflow stage gates were forced with `--force`:"
            )
            lines.append("")
            lines.append("| Stage | Blocked Stages | Reason | Actor | Overridden At |")
            lines.append("| :--- | :--- | :--- | :--- | :--- |")
            for override in report.overrides:
                blocked = ", ".join(s.value for s in override.blocked_stages) or "-"
                lines.append(
                    f"| {_md_cell(override.stage.value)} "
                    f"| {_md_cell(blocked)} "
                    f"| {_md_cell(override.reason)} "
                    f"| {_md_cell(override.actor or '-')} "
                    f"| {_md_cell(override.overridden_at or '-')} |"
                )
            lines.append("")

        lines.append("## Workflow Stage Status")
        lines.append("")
        lines.append("| Stage | Status | Artifact | Approvals | Evidences | Updated At | Note |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        stage_map = {record.stage: record for record in report.stages}
        for stage in STAGE_ORDER:
            record = stage_map.get(stage, StageRecord(stage=stage))
            approvals = (
                ", ".join(
                    f"{app.reviewer or 'reviewer'} ({app.approved_at or '-'})"
                    for app in record.approvals
                )
                or "-"
            )
            lines.append(
                f"| {_md_cell(record.stage.value)} "
                f"| {_md_cell(record.status.value)} "
                f"| {_md_cell(record.artifact_path or '-')} "
                f"| {_md_cell(approvals)} "
                f"| {len(record.evidences)} "
                f"| {_md_cell(record.updated_at or '-')} "
                f"| {_md_cell(record.note or '-')} |"
            )
        lines.append("")

        lines.append("## Execution Evidence")
        lines.append("")
        evidence_rows = _collect_evidence_rows(report, evidence_summary)
        if evidence_rows:
            lines.append("| Category | Summary | Path | Recorded At |")
            lines.append("| :--- | :--- | :--- | :--- |")
            for cat, summary, path, recorded_at in evidence_rows:
                lines.append(
                    f"| {_md_cell(cat)} "
                    f"| {_md_cell(summary or '-')} "
                    f"| {_md_cell(path or '-')} "
                    f"| {_md_cell(recorded_at or '-')} |"
                )
        else:
            lines.append("- No execution evidence recorded.")
        lines.append("")

        lines.append("## Verification Suites")
        lines.append("")
        if report.verifications:
            lines.append(
                "| Suite | Verdict | Total | Failed | Skipped | Duration (s) | Report Path | Summary |"
            )
            lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
            for verify in report.verifications:
                v_label = "PASS" if verify.passed else "FAIL"
                lines.append(
                    f"| {_md_cell(verify.suite or 'default')} "
                    f"| {v_label} "
                    f"| {verify.total} "
                    f"| {verify.failed} "
                    f"| {verify.skipped} "
                    f"| {verify.duration_seconds:.2f} "
                    f"| {_md_cell(verify.report_path or '-')} "
                    f"| {_md_cell(verify.summary or '-')} |"
                )
            failed_details = [
                (verify.suite or "default", failure)
                for verify in report.verifications
                for failure in verify.failures
            ]
            if failed_details:
                lines.append("")
                lines.append("### Verification Failures")
                lines.append("")
                for suite_name, detail in failed_details:
                    lines.append(f"- `{_md_cell(suite_name)}`: {_md_cell(detail)}")
        else:
            lines.append("- No verification suites recorded.")
        lines.append("")

        if metrics is not None:
            lines.append("## Workflow Metrics & Drift")
            lines.append("")
            drift = metrics.get("drift") if isinstance(metrics.get("drift"), Mapping) else {}
            if drift.get("drifted"):
                reasons = "; ".join(str(r) for r in drift.get("reasons", [])) or "code changed"
                lines.append(f"- **WARNING (DRIFT):** {_md_cell(reasons)}")
            elif drift.get("current_git_head"):
                lines.append(
                    f"- Git HEAD: `{_md_cell(drift.get('current_git_head'))}` "
                    f"(dirty=`{str(bool(drift.get('current_git_dirty'))).lower()}`)"
                )
            lines.append(
                f"- Recorded Events: `{metrics.get('total_events', 0)}` "
                f"(span: `{metrics.get('span_seconds', 0.0)}s`, "
                f"gate blocks: `{metrics.get('gate_blocks', 0)}`, "
                f"rejections: `{metrics.get('rejections', 0)}`, "
                f"overrides: `{metrics.get('overrides', 0)}`)"
            )
            build_m = metrics.get("build") if isinstance(metrics.get("build"), Mapping) else {}
            verify_m = metrics.get("verify") if isinstance(metrics.get("verify"), Mapping) else {}
            if build_m.get("runs"):
                lines.append(
                    f"- Build Stats: runs=`{build_m.get('runs')}`, "
                    f"passed=`{build_m.get('passed')}`, "
                    f"failed=`{build_m.get('failed')}`, "
                    f"first_pass=`{str(build_m.get('first_pass')).lower()}`, "
                    f"retries=`{build_m.get('retries')}`"
                )
            if verify_m.get("runs"):
                lines.append(
                    f"- Verify Stats: runs=`{verify_m.get('runs')}`, "
                    f"passed=`{verify_m.get('passed')}`, "
                    f"failed=`{verify_m.get('failed')}`, "
                    f"first_pass=`{str(verify_m.get('first_pass')).lower()}`, "
                    f"retries=`{verify_m.get('retries')}`"
                )
            dup = metrics.get("duplicate_approvals")
            if isinstance(dup, Mapping) and dup:
                dup_str = ", ".join(f"{k}={v}" for k, v in sorted(dup.items()))
                lines.append(f"- Duplicate Approvals: `{_md_cell(dup_str)}`")
            lines.append("")

        lines.append("## Overall Verdict")
        lines.append("")
        lines.append(f"- Overall Passed: `{str(report.overall_passed).lower()}` ({verdict})")
        if report.summary:
            lines.append(f"- Summary: {_md_cell(report.summary)}")
        lines.append("")
        return "\n".join(lines)


def _collect_evidence_rows(
    report: AcceptanceReport,
    evidence_summary: Mapping[str, Any] | None,
) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    seen_paths: set[str] = set()

    for record in report.stages:
        for ev in record.evidences:
            if not isinstance(ev, EvidenceRef) or ev.kind == "report":
                continue
            path_str = ev.path or ""
            if path_str:
                seen_paths.add(path_str)
            rows.append((ev.kind, ev.summary, path_str, ev.recorded_at))

    if evidence_summary:
        for category in ("status", "source", "build", "triage", "deploy", "probe", "stats", "verify"):
            entries = evidence_summary.get(category)
            if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
                continue
            for item in entries:
                if not isinstance(item, Mapping):
                    continue
                path_str = str(item.get("path") or "")
                if path_str and path_str in seen_paths:
                    continue
                if path_str:
                    seen_paths.add(path_str)
                summary = str(item.get("summary") or "")
                recorded_at = str(item.get("recorded_at") or "")
                rows.append((category, summary, path_str, recorded_at))

    return rows


__all__ = ["StandardReportOptions", "StandardReportRenderer"]
