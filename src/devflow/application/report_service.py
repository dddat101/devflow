"""Acceptance report generation application service."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from devflow.adapters.registry import AdapterRegistry
from devflow.application._common import (
    ensure_presenter,
    invoke_with_supported_kwargs,
    resolve_run_id,
    utc_now_iso,
)
from devflow.config.models import DevflowConfig
from devflow.domain.exceptions import ConfigError
from devflow.domain.models import (
    STAGE_ORDER,
    AcceptanceReport,
    EvidenceRef,
    VerifyResult,
    WorkItemState,
)
from devflow.domain.stages import Stage, StagePolicy, StageStatus
from devflow.ports.presenter import ConsolePresenter
from devflow.ports.store import StateStore

_VALID_FORMAT_FLAGS: frozenset[str] = frozenset({"both", "md", "markdown", "json"})


def _atomic_write_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _verify_result_from_evidence(ev: EvidenceRef, run_dir: Path) -> VerifyResult:
    if ev.path:
        cand = Path(ev.path)
        if not cand.is_absolute() and not cand.is_file():
            cand = run_dir / cand
        doc = _load_json_dict(cand)
        if doc is not None:
            return VerifyResult.from_dict(doc)

    meta = dict(ev.metadata)
    return VerifyResult(
        suite=meta.get("suite", ""),
        passed=meta.get("passed", "True").lower() == "true",
        total=int(meta.get("total", "0") or 0),
        failed=int(meta.get("failed", "0") or 0),
        skipped=int(meta.get("skipped", "0") or 0),
        summary=ev.summary,
        report_path=ev.path,
    )


class ReportService:
    """Enforces report gate policy and generates Markdown/JSON Acceptance Reports."""

    def __init__(
        self,
        config: DevflowConfig,
        store: StateStore,
        registry: AdapterRegistry,
        presenter: ConsolePresenter | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._registry = registry
        self._presenter = ensure_presenter(presenter)

    def generate(
        self,
        run_id: str | None = None,
        output_dir: Path | str | None = None,
        fmt: str = "both",
        force: bool = False,
        reason: str = "",
        *,
        actor: str = "",
        metrics: Mapping[str, Any] | None = None,
    ) -> AcceptanceReport:
        """Validate workflow gate, aggregate evidence, render reports, and update state."""
        if not self._config.report.enabled:
            raise ConfigError("Report adapter is disabled in configuration.")
        normalized_fmt = fmt.strip().lower() if isinstance(fmt, str) else ""
        if normalized_fmt not in _VALID_FORMAT_FLAGS:
            raise ConfigError(
                f"Invalid report format {fmt!r}; expected one of {sorted(_VALID_FORMAT_FLAGS)}."
            )

        resolved_run_id = resolve_run_id(self._store, run_id, required=True)
        assert resolved_run_id is not None
        state = self._store.load_state(resolved_run_id)
        now_iso = utc_now_iso()

        self._presenter.step(f"Checking report gate for run '{resolved_run_id}'")
        override = StagePolicy.check_report_gate(
            state,
            force=force,
            reason=reason,
            actor=actor,
            now_iso=now_iso,
        )
        if override is not None:
            state = replace(
                state,
                overrides=(*state.overrides, override),
                updated_at=now_iso,
            )
            blocked_names = ", ".join(item.value for item in override.blocked_stages)
            self._presenter.warn(
                f"Report gate forced (blocked: {blocked_names}; reason: {override.reason})"
            )

        renderer = self._registry.resolve(
            "report",
            self._config.report.adapter,
            self._config.report.options,
        )

        target_formats = self._resolve_output_formats(normalized_fmt, renderer)
        run_dir = self._store.run_dir(resolved_run_id)
        dest_dir = Path(output_dir).resolve() if output_dir is not None else run_dir

        md_path: str | None = (
            str(dest_dir / "05_acceptance_report.md")
            if "markdown" in target_formats
            else None
        )
        json_path: str | None = (
            str(dest_dir / "05_acceptance_report.json")
            if "json" in target_formats
            else None
        )

        verifications, evidence_summary = self._collect_evidence(state, run_dir)
        overall_passed = (
            override is None
            and bool(verifications)
            and all(item.passed for item in verifications)
            and state.stages[Stage.TEST].status
            not in {StageStatus.FAILED, StageStatus.STALE}
            and not self._has_unsatisfied_forced_override(state, verifications)
        )
        summary = self._build_summary(overall_passed, verifications, override is not None)

        primary_artifact = md_path or json_path
        report_ev = EvidenceRef(
            kind="report",
            summary=summary,
            path=primary_artifact,
            recorded_at=now_iso,
            metadata=(("overall_passed", str(overall_passed)),),
        )
        next_state = StagePolicy.record_execution_evidence(
            state,
            Stage.REPORT,
            evidence=report_ev,
            passed=True,
            invalidate_downstream=False,
            note=summary,
            now_iso=now_iso,
        )
        report_record = replace(
            next_state.stages[Stage.REPORT],
            artifact_path=primary_artifact,
        )
        next_state = replace(
            next_state,
            stages={**next_state.stages, Stage.REPORT: report_record},
            updated_at=now_iso,
        )

        ordered_stages = tuple(next_state.stages[s] for s in STAGE_ORDER)
        report = AcceptanceReport(
            work_id=next_state.work_id,
            title=next_state.title,
            profile=next_state.profile,
            generated_at=now_iso,
            overall_passed=overall_passed,
            stages=ordered_stages,
            overrides=next_state.overrides,
            verifications=verifications,
            summary=summary,
            markdown_path=md_path,
            json_path=json_path,
        )

        if isinstance(metrics, Mapping):
            drift_info = metrics.get("drift") if isinstance(metrics.get("drift"), Mapping) else {}
            if drift_info.get("drifted"):
                reasons = "; ".join(str(r) for r in drift_info.get("reasons", []))
                self._presenter.warn(f"Code drift detected since last passing verify: {reasons}")

        if "markdown" in target_formats:
            md_text = self._render_markdown(renderer, report, evidence_summary, metrics=metrics)
            self._write_report_file(
                resolved_run_id, output_dir, "05_acceptance_report.md", md_text
            )

        if "json" in target_formats:
            json_text = self._render_json(renderer, report, evidence_summary, metrics=metrics)
            self._write_report_file(
                resolved_run_id, output_dir, "05_acceptance_report.json", json_text
            )

        self._store.save_state(next_state)
        self._presenter.info(
            f"Generated acceptance report for '{resolved_run_id}' (overall_passed={overall_passed})"
        )
        return report

    def _resolve_output_formats(self, requested: str, renderer: Any) -> tuple[str, ...]:
        if requested in {"md", "markdown"}:
            return ("markdown",)
        if requested == "json":
            return ("json",)
        opts = getattr(renderer, "options", None)
        configured = getattr(opts, "formats", None)
        if configured:
            return tuple(configured)
        raw_cfg = self._config.report.options.get("formats")
        if isinstance(raw_cfg, (list, tuple)) and raw_cfg:
            return tuple(str(x) for x in raw_cfg)
        return ("markdown", "json")

    def _render_markdown(
        self,
        renderer: Any,
        report: AcceptanceReport,
        evidence_summary: Mapping[str, Any],
        *,
        metrics: Mapping[str, Any] | None = None,
    ) -> str:
        if hasattr(renderer, "render_markdown"):
            return str(
                invoke_with_supported_kwargs(
                    renderer.render_markdown,
                    report,
                    optional_kwargs={
                        "evidence_summary": evidence_summary,
                        "metrics": metrics,
                    },
                )
            )
        return str(renderer.render(report, self._config.report.options))

    def _render_json(
        self,
        renderer: Any,
        report: AcceptanceReport,
        evidence_summary: Mapping[str, Any],
        *,
        metrics: Mapping[str, Any] | None = None,
    ) -> str:
        if hasattr(renderer, "render_json"):
            return str(
                invoke_with_supported_kwargs(
                    renderer.render_json,
                    report,
                    optional_kwargs={
                        "evidence_summary": evidence_summary,
                        "metrics": metrics,
                    },
                )
            )
        payload: dict[str, Any] = {
            "schema_version": 1,
            **report.to_dict(),
            "evidence": dict(evidence_summary),
        }
        if metrics is not None:
            payload["metrics"] = dict(metrics)
        return json.dumps(payload, indent=2, sort_keys=True) + "\n"

    def _write_report_file(
        self,
        run_id: str,
        output_dir: Path | str | None,
        filename: str,
        content: str,
    ) -> Path:
        if output_dir is None:
            return self._store.write_artifact_text(run_id, filename, content)
        return _atomic_write_file(Path(output_dir).resolve() / filename, content)

    def _collect_evidence(
        self,
        state: WorkItemState,
        run_dir: Path,
    ) -> tuple[tuple[VerifyResult, ...], dict[str, list[dict[str, Any]]]]:
        evidence_dir = self._store.evidence_dir(state.work_id)
        categories: dict[str, list[dict[str, Any]]] = {
            "status": [],
            "build": [],
            "triage": [],
            "deploy": [],
            "probe": [],
            "stats": [],
            "verify": [],
        }

        raw_verifications: list[VerifyResult] = []
        seen_verify_paths: set[str] = set()
        test_record = state.stages.get(Stage.TEST)
        if test_record is not None:
            for ev in test_record.evidences:
                if ev.kind != "verify":
                    continue
                if ev.path:
                    seen_verify_paths.add(str(Path(ev.path)))
                raw_verifications.append(_verify_result_from_evidence(ev, run_dir))

        if evidence_dir.is_dir():
            for json_path in sorted(evidence_dir.glob("*.json")):
                doc = _load_json_dict(json_path)
                if doc is None:
                    continue
                name = json_path.name
                entry = {
                    "path": str(json_path),
                    "summary": str(doc.get("summary") or ""),
                    "recorded_at": str(doc.get("recorded_at") or ""),
                }
                if name.startswith("status_"):
                    categories["status"].append(entry)
                elif name.startswith("build_"):
                    categories["build"].append(entry)
                elif name.startswith("triage_"):
                    categories["triage"].append(entry)
                elif name.startswith("deploy_"):
                    categories["deploy"].append(entry)
                elif name.startswith("probe_"):
                    categories["probe"].append(entry)
                elif name.startswith("stats_"):
                    categories["stats"].append(entry)
                elif name.startswith("verify_"):
                    categories["verify"].append(entry)
                    if str(json_path) not in seen_verify_paths:
                        seen_verify_paths.add(str(json_path))
                        raw_verifications.append(VerifyResult.from_dict(doc))

        # Keep latest VerifyResult per suite while preserving latest execution order.
        latest_by_key: dict[str, VerifyResult] = {}
        for idx, item in enumerate(raw_verifications):
            key = item.suite.strip() or f"_anon_{idx}"
            if key in latest_by_key:
                del latest_by_key[key]
            latest_by_key[key] = item

        return (tuple(latest_by_key.values()), categories)

    def _has_unsatisfied_forced_override(
        self,
        state: WorkItemState,
        verifications: tuple[VerifyResult, ...],
    ) -> bool:
        required_approval = frozenset(self._config.workflow.required_stages())
        dev_record = state.stages.get(Stage.DEVELOP)
        latest_build_ok = False
        if dev_record is not None:
            for ev in reversed(dev_record.evidences):
                if ev.kind == "build":
                    latest_build_ok = (
                        dict(ev.metadata).get("succeeded", "").lower() == "true"
                    )
                    break

        verify_ok = (
            bool(verifications)
            and all(item.passed for item in verifications)
            and state.stages[Stage.TEST].status
            not in {StageStatus.FAILED, StageStatus.STALE}
        )

        for ov in state.overrides:
            if ov.stage in required_approval:
                rec = state.stages.get(ov.stage)
                if rec is None or rec.status != StageStatus.APPROVED:
                    return True
            elif ov.stage == Stage.DEVELOP and not latest_build_ok:
                return True
            elif ov.stage == Stage.TEST and not verify_ok:
                return True
        return False

    @staticmethod
    def _build_summary(
        overall_passed: bool,
        verifications: tuple[VerifyResult, ...],
        forced: bool,
    ) -> str:
        suite_count = len(verifications)
        passed_count = sum(1 for v in verifications if v.passed)
        verdict = "PASSED" if overall_passed else "FAILED"
        suffix = " (forced override active)" if forced else ""
        if suite_count == 0:
            return f"Verdict {verdict}: no verification suites recorded{suffix}"
        return f"Verdict {verdict}: {passed_count}/{suite_count} verification suite(s) passed{suffix}"


__all__ = ["ReportService"]
