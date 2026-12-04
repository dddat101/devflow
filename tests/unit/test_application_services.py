"""Unit tests for StandardReportRenderer and Workflow/Execution/Report services."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path
from typing import Any

import pytest

from devflow.adapters import AdapterRegistry, create_default_registry
from devflow.adapters.report_standard import StandardReportOptions, StandardReportRenderer
from devflow.application import (
    ExecutionService,
    ReportService,
    WorkflowService,
)
from devflow.config.models import (
    AdapterSectionConfig,
    DevflowConfig,
    ProjectConfig,
    VerifyConfig,
    WorkflowConfig,
)
from devflow.domain.exceptions import ConfigError, ExecutionError, GateBlockedError
from devflow.domain.models import (
    AcceptanceReport,
    DeployResult,
    EvidenceRef,
    GateOverrideRecord,
    StageRecord,
    VerifyResult,
)
from devflow.domain.stages import STAGE_ORDER, Stage, StageStatus
from devflow.infra.runner import FakeCommandRunner
from devflow.infra.store import FileStateStore
from devflow.ports.adapters import ReportRenderer
from devflow.ports.runner import CommandResult
from devflow.presentation import TerminalPresenter


def _init_git_stub_responses() -> list[CommandResult]:
    return [
        CommandResult(argv=("git",), returncode=0, stdout="main\n"),
        CommandResult(argv=("git",), returncode=0, stdout="abc1234 Initial commit\n"),
        CommandResult(argv=("git",), returncode=0, stdout=""),
    ]


def _netlab_upgrade_json(
    *,
    ok: bool = True,
    error_kind: str = "execution",
    error_msg: str = "Active bank did not switch after reboot",
) -> str:
    if not ok:
        return json.dumps(
            {
                "schema_version": 1,
                "ok": False,
                "error": {"kind": error_kind, "message": error_msg},
            }
        )
    return json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "upgrade": {
                "image_name": "firmware_update.img",
                "image_bytes": 1024,
                "pre_boot": {"active_bank": "bank_a", "sequence": "10"},
                "post_boot": {"active_bank": "bank_b", "sequence": "11"},
                "bank_switched": True,
                "rebooted": True,
                "reboot_recovery_s": 12.0,
            },
        }
    )


def _write_scorecard(path: Path, *, test_id: str, verdict: str, summary: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "test_id": test_id,
        "title": f"Scenario {test_id}",
        "verdict": verdict,
        "summary": summary,
        "checks": [],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_capture_manifest(evidence_dir: Path, *, test_id: str) -> None:
    captures_dir = evidence_dir / "captures"
    captures_dir.mkdir(parents=True, exist_ok=True)
    pcap = captures_dir / f"{test_id}.pcap"
    pcap.write_bytes(b"PCAP")
    manifest = {
        "schema_version": 1,
        "entries": [
            {
                "test_id": test_id,
                "outcome": "passed",
                "files": {"wan": {"path": str(pcap)}},
            }
        ],
    }
    (captures_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


def _make_basic_config(
    project_root: Path,
    *,
    deploy_enabled: bool = True,
    deploy_adapter: str = "command",
    deploy_options: dict[str, Any] | None = None,
    verify_config: VerifyConfig | None = None,
    build_options: dict[str, Any] | None = None,
) -> DevflowConfig:
    artifact = project_root / "build" / "default" / "app.bin"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b"BIN_DATA")

    b_opts = build_options or {
        "build_cmd_template": "make {profile}",
        "artifact_template": "build/{profile}/app.bin",
    }
    d_opts = (
        deploy_options
        if deploy_options is not None
        else ({"cmd_template": "flash.sh --image {image}"} if deploy_adapter == "command" else {})
    )
    v_cfg = verify_config or VerifyConfig(
        adapter="command",
        enabled=True,
        options={"cmd_template": "run_tests.sh --suite {suite}"},
    )
    return DevflowConfig(
        project_root=project_root.resolve(),
        project=ProjectConfig(name="demo-project", profile="default"),
        workflow=WorkflowConfig(state_dir=".devflow", require_approval=("analyze", "plan")),
        source=AdapterSectionConfig(adapter="git", enabled=True, options={"repo_path": "."}),
        build=AdapterSectionConfig(adapter="command", enabled=True, options=b_opts),
        deploy=AdapterSectionConfig(adapter=deploy_adapter, enabled=deploy_enabled, options=d_opts),
        verify=v_cfg,
        report=AdapterSectionConfig(
            adapter="standard",
            enabled=True,
            options={"formats": ["markdown", "json"]},
        ),
    )


def _make_presenter() -> tuple[TerminalPresenter, io.StringIO, io.StringIO]:
    out = io.StringIO()
    err = io.StringIO()
    return TerminalPresenter(out, err, color=False, verbose=True), out, err


def test_execution_commands_run_freely_without_active_run_and_without_approved_plan(
    tmp_path: Path,
) -> None:
    cfg = _make_basic_config(tmp_path)
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()

    # Part 1: No active run at all.
    runner_no_run = FakeCommandRunner(
        responses=[
            *_init_git_stub_responses(),  # status
            CommandResult(argv=(), returncode=0, stdout="built\n"),  # build
            CommandResult(argv=(), returncode=0, stdout="deployed\n"),  # deploy
            CommandResult(argv=(), returncode=0, stdout="verified\n"),  # verify
            *_init_git_stub_responses(),  # pipeline -> status
            CommandResult(argv=(), returncode=0, stdout="built\n"),  # pipeline -> build
            CommandResult(argv=(), returncode=0, stdout="deployed\n"),  # pipeline -> deploy
            CommandResult(argv=(), returncode=0, stdout="verified\n"),  # pipeline -> verify
        ]
    )
    exec_no_run = ExecutionService(cfg, store, registry, runner=runner_no_run, presenter=presenter)

    assert store.get_active_run_id() is None
    st_res = exec_no_run.status()
    assert st_res.run_id is None
    assert st_res.source is not None and st_res.source.branch == "main"

    b_res = exec_no_run.build()
    assert b_res.succeeded is True
    assert b_res.evidence_path is None

    d_res = exec_no_run.deploy(image=str(tmp_path / "build" / "default" / "app.bin"))
    assert d_res.succeeded is True
    assert d_res.evidence_path is None

    v_res = exec_no_run.verify()
    assert v_res.passed is True
    assert v_res.evidence_paths == ()

    p_res = exec_no_run.pipeline()
    assert p_res.succeeded is True
    assert p_res.aborted_at is None
    assert not (tmp_path / ".devflow" / "runs").exists()

    # Part 2: Active run exists, but ANALYZE and PLAN are still PENDING.
    wf = WorkflowService(cfg, store, presenter=presenter)
    created = wf.create_run("Ad-hoc firmware test", run_id="WI-ADHOC")
    assert created.stages[Stage.ANALYZE].status == StageStatus.PENDING
    assert created.stages[Stage.PLAN].status == StageStatus.PENDING

    runner_with_run = FakeCommandRunner(
        responses=[
            *_init_git_stub_responses(),  # status
            CommandResult(argv=(), returncode=0, stdout="built\n"),  # build
            CommandResult(argv=(), returncode=0, stdout="deployed\n"),  # deploy
            CommandResult(argv=(), returncode=0, stdout="verified\n"),  # verify
            *_init_git_stub_responses(),  # pipeline -> status
            CommandResult(argv=(), returncode=0, stdout="built\n"),  # pipeline -> build
            CommandResult(argv=(), returncode=0, stdout="deployed\n"),  # pipeline -> deploy
            CommandResult(argv=(), returncode=0, stdout="verified\n"),  # pipeline -> verify
        ]
    )
    exec_with_run = ExecutionService(
        cfg, store, registry, runner=runner_with_run, presenter=presenter
    )

    st2 = exec_with_run.status()
    assert st2.run_id == "WI-ADHOC"
    assert st2.evidence_path is not None and Path(st2.evidence_path).is_file()

    b2 = exec_with_run.build()
    assert b2.succeeded is True
    assert b2.evidence_path is not None and Path(b2.evidence_path).is_file()

    d2 = exec_with_run.deploy(image=str(tmp_path / "build" / "default" / "app.bin"))
    assert d2.succeeded is True
    assert d2.evidence_path is not None and Path(d2.evidence_path).is_file()

    v2 = exec_with_run.verify()
    assert v2.passed is True
    assert len(v2.evidence_paths) == 1 and Path(v2.evidence_paths[0]).is_file()

    p2 = exec_with_run.pipeline()
    assert p2.succeeded is True

    reloaded = store.load_state("WI-ADHOC")
    assert reloaded.stages[Stage.ANALYZE].status == StageStatus.PENDING
    assert reloaded.stages[Stage.PLAN].status == StageStatus.PENDING
    assert reloaded.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert reloaded.stages[Stage.TEST].status == StageStatus.PASSED

    ev_files = sorted(p.name for p in store.evidence_dir("WI-ADHOC").glob("*.json"))
    assert any(name.startswith("status_") for name in ev_files)
    assert any(name.startswith("build_") for name in ev_files)
    assert any(name.startswith("deploy_") for name in ev_files)
    assert any(name.startswith("verify_") for name in ev_files)
    for ev_path in store.evidence_dir("WI-ADHOC").glob("*.json"):
        doc = json.loads(ev_path.read_text(encoding="utf-8"))
        assert doc["schema_version"] == 1


def test_new_build_after_passed_test_marks_test_and_report_stale(tmp_path: Path) -> None:
    cfg = _make_basic_config(tmp_path, deploy_enabled=False, deploy_adapter="noop")
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()

    wf = WorkflowService(cfg, store, presenter=presenter)
    wf.create_run("Stale invalidation check", run_id="WI-STALE")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")

    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="build-1\n"),
            CommandResult(argv=(), returncode=0, stdout="verify-1\n"),
            CommandResult(argv=(), returncode=0, stdout="build-2\n"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    report_svc = ReportService(cfg, store, registry, presenter=presenter)

    exec_svc.build()
    exec_svc.verify()
    initial_report = report_svc.generate()
    assert initial_report.overall_passed is True

    state_before_rebuild = store.load_state("WI-STALE")
    assert state_before_rebuild.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert state_before_rebuild.stages[Stage.TEST].status == StageStatus.PASSED
    assert state_before_rebuild.stages[Stage.REPORT].status == StageStatus.PASSED

    # Trigger a newer build -> TEST and REPORT must immediately transition to STALE.
    exec_svc.build()
    state_after_rebuild = store.load_state("WI-STALE")
    assert state_after_rebuild.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert len(state_after_rebuild.stages[Stage.DEVELOP].evidences) == 2
    assert state_after_rebuild.stages[Stage.TEST].status == StageStatus.STALE
    assert state_after_rebuild.stages[Stage.REPORT].status == StageStatus.STALE

    # Report gate must block with GateBlockedError (exit code 3).
    with pytest.raises(GateBlockedError) as exc_info:
        report_svc.generate()
    assert exc_info.value.exit_code == 3

    # Also verify a new deploy after report PASSED marks REPORT STALE.
    runner_deploy = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="verify-2\n"),
            CommandResult(argv=(), returncode=0, stdout="deploy-2\n"),
        ]
    )
    cfg_deploy = _make_basic_config(tmp_path, deploy_enabled=True, deploy_adapter="command")
    exec_deploy_svc = ExecutionService(
        cfg_deploy, store, registry, runner=runner_deploy, presenter=presenter
    )
    report_deploy_svc = ReportService(cfg_deploy, store, registry, presenter=presenter)
    exec_deploy_svc.verify()
    report_deploy_svc.generate()
    assert store.load_state("WI-STALE").stages[Stage.REPORT].status == StageStatus.PASSED

    exec_deploy_svc.deploy(image=str(tmp_path / "build" / "default" / "app.bin"))
    after_deploy = store.load_state("WI-STALE")
    assert after_deploy.stages[Stage.TEST].status == StageStatus.STALE
    assert after_deploy.stages[Stage.REPORT].status == StageStatus.STALE
    with pytest.raises(GateBlockedError):
        report_deploy_svc.generate()


def test_report_generate_with_force_records_override_and_renders_markdown_and_json(
    tmp_path: Path,
) -> None:
    cfg = _make_basic_config(tmp_path, deploy_enabled=False, deploy_adapter="noop")
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()

    wf = WorkflowService(cfg, store, presenter=presenter)
    wf.create_run("Emergency release check", run_id="WI-FORCE")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")

    runner = FakeCommandRunner(
        responses=[
            *_init_git_stub_responses(),
            CommandResult(argv=(), returncode=0, stdout="build-1\n"),
            CommandResult(argv=(), returncode=0, stdout="verify-1\n"),
            CommandResult(argv=(), returncode=0, stdout="build-2\n"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    report_svc = ReportService(cfg, store, registry, presenter=presenter)

    exec_svc.status()
    exec_svc.build()
    exec_svc.verify()
    exec_svc.build()  # Marks TEST STALE.

    with pytest.raises(GateBlockedError):
        report_svc.generate(force=True, reason="   ")

    report = report_svc.generate(force=True, reason="hotfix urgency verified manually")
    assert isinstance(report, AcceptanceReport)
    assert report.overall_passed is False
    assert len(report.overrides) == 1
    assert report.overrides[0].stage == Stage.REPORT
    assert report.overrides[0].reason == "hotfix urgency verified manually"
    assert Stage.TEST in report.overrides[0].blocked_stages

    reloaded = store.load_state("WI-FORCE")
    assert len(reloaded.overrides) == 1
    assert reloaded.overrides[0].reason == "hotfix urgency verified manually"

    md_path = store.run_dir("WI-FORCE") / "05_acceptance_report.md"
    json_path = store.run_dir("WI-FORCE") / "05_acceptance_report.json"
    assert md_path.is_file()
    assert json_path.is_file()
    assert report.markdown_path == str(md_path)
    assert report.json_path == str(json_path)

    md_text = md_path.read_text(encoding="utf-8")
    assert md_text.isascii()
    assert "WI-FORCE" in md_text
    assert "Gate Override Warnings" in md_text
    assert "hotfix urgency verified manually" in md_text
    assert "Workflow Stage Status" in md_text
    assert "| test | stale |" in md_text
    assert "evidence/build_" in md_text
    assert "evidence/status_" in md_text
    assert "FAIL" in md_text

    json_doc = json.loads(json_path.read_text(encoding="utf-8"))
    assert json_doc["schema_version"] == 1
    assert json_doc["work_id"] == "WI-FORCE"
    assert json_doc["overall_passed"] is False
    assert len(json_doc["overrides"]) == 1
    assert json_doc["overrides"][0]["reason"] == "hotfix urgency verified manually"
    assert len(json_doc["stages"]) == 5

    # Renderer registration & strict option validation checks.
    resolved_std = registry.resolve("report", "standard", {"formats": ["markdown", "json"]})
    resolved_md = registry.resolve("report", "markdown", {})
    assert isinstance(resolved_std, StandardReportRenderer)
    assert isinstance(resolved_std, ReportRenderer)
    assert isinstance(resolved_md, StandardReportRenderer)
    assert resolved_std.validate_options({"formats": ["json"]}) == StandardReportOptions(
        formats=("json",)
    )
    with pytest.raises(ConfigError):
        resolved_std.validate_options({"formats": ["html"]})
    with pytest.raises(ConfigError):
        resolved_std.validate_options({"formats": []})
    with pytest.raises(ConfigError):
        resolved_std.validate_options({"unknown_key": True})

    # Custom output_dir + formats=["json"] single-format report generation.
    json_only_cfg = DevflowConfig(
        project_root=tmp_path.resolve(),
        project=cfg.project,
        workflow=cfg.workflow,
        source=cfg.source,
        build=cfg.build,
        deploy=cfg.deploy,
        verify=cfg.verify,
        report=AdapterSectionConfig(
            adapter="standard",
            enabled=True,
            options={"formats": ["json"]},
        ),
    )
    out_dir = tmp_path / "custom-reports"
    json_only_report = ReportService(
        json_only_cfg, store, registry, presenter=presenter
    ).generate(output_dir=out_dir, force=True, reason="export json only")
    assert json_only_report.markdown_path is None
    assert json_only_report.json_path == str((out_dir / "05_acceptance_report.json").resolve())
    assert not (out_dir / "05_acceptance_report.md").exists()
    assert (out_dir / "05_acceptance_report.json").is_file()


def test_config_errors_and_dry_run_do_not_corrupt_passed_stages(tmp_path: Path) -> None:
    cfg = _make_basic_config(
        tmp_path,
        deploy_enabled=True,
        deploy_adapter="netlab_dut",
        deploy_options={"netlab_profile": "physical", "use_sudo": "never"},
        build_options={
            "build_cmd_template": "make {profile} {env_flag}",
            "env_map": {"dev": "ENV=dev"},
            "artifact_template": "build/{profile}/app.bin",
        },
    )
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    WorkflowService(cfg, store, presenter=presenter).create_run(
        "Config guard", run_id="WI-GUARD"
    )

    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="built\n"),
            CommandResult(argv=(), returncode=0, stdout=_netlab_upgrade_json(ok=True)),
            CommandResult(argv=(), returncode=0, stdout="verified\n"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    exec_svc.build(env_name="dev")
    exec_svc.deploy(image=str(tmp_path / "build" / "default" / "app.bin"))
    exec_svc.verify()

    # ConfigError from invalid --env or missing image must NOT flip PASSED to FAILED.
    with pytest.raises(ConfigError):
        exec_svc.build(env_name="unknown-env")
    with pytest.raises(ConfigError):
        exec_svc.verify(mode="probe", scenario="bad-combo")
    reloaded = store.load_state("WI-GUARD")
    assert reloaded.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert reloaded.stages[Stage.TEST].status == StageStatus.PASSED

    # Dry-run build/deploy/verify must NOT add evidence or mark TEST STALE.
    ev_before = len(list(store.evidence_dir("WI-GUARD").glob("*.json")))
    dry_build = exec_svc.build(dry_run=True)
    dry_deploy = exec_svc.deploy(
        image=str(tmp_path / "build" / "default" / "app.bin"), dry_run=True
    )
    dry_verify = exec_svc.verify(dry_run=True)
    assert dry_build.dry_run is True and dry_build.evidence_path is None
    assert dry_deploy.dry_run is True and dry_deploy.evidence_path is None
    assert dry_verify.dry_run is True and dry_verify.evidence_paths == ()
    assert len(list(store.evidence_dir("WI-GUARD").glob("*.json"))) == ev_before
    assert store.load_state("WI-GUARD").stages[Stage.TEST].status == StageStatus.PASSED


def test_pipeline_aborts_immediately_when_deploy_fails(tmp_path: Path) -> None:
    fw_img = tmp_path / "dist" / "default" / "firmware_update.img"
    fw_img.parent.mkdir(parents=True, exist_ok=True)
    fw_img.write_bytes(b"FW_PAYLOAD")

    cfg = DevflowConfig(
        project_root=tmp_path.resolve(),
        project=ProjectConfig(name="gateway-fw", profile="default"),
        workflow=WorkflowConfig(state_dir=".devflow", require_approval=("analyze", "plan")),
        source=AdapterSectionConfig(adapter="git", enabled=True, options={"repo_path": "."}),
        build=AdapterSectionConfig(
            adapter="command",
            enabled=True,
            options={
                "build_cmd_template": "fw_build {profile}",
                "artifact_template": "dist/{profile}/firmware_update.img",
            },
        ),
        deploy=AdapterSectionConfig(
            adapter="netlab_dut",
            enabled=True,
            options={
                "netlab_profile": "physical",
                "default_netns": "ns-pc",
                "use_sudo": "never",
            },
        ),
        verify=VerifyConfig(
            adapter="netlab",
            enabled=True,
            options={"netlab_profile": "physical", "use_sudo": "never"},
        ),
    )

    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    WorkflowService(cfg, store, presenter=presenter).create_run(
        "Unchanged bank failure", run_id="WI-ABORT"
    )

    runner = FakeCommandRunner(
        responses=[
            *_init_git_stub_responses(),  # status
            CommandResult(argv=(), returncode=0, stdout="built ok\n"),  # build
            CommandResult(
                argv=(),
                returncode=1,
                stdout=_netlab_upgrade_json(
                    ok=False,
                    error_kind="execution",
                    error_msg="Active bank did not switch after reboot",
                ),
            ),  # deploy fails hard
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)

    with pytest.raises(ExecutionError, match="Active bank did not switch"):
        exec_svc.pipeline()

    # Ensure verify/pytest/dut probe/dut status were NEVER called after deploy failed.
    assert len(runner.calls) == 5  # 3 git + 1 build + 1 deploy
    assert all("pytest" not in call.argv[0] for call in runner.calls)
    assert not any("probe" in call.argv or "status" in call.argv for call in runner.calls[4:])

    reloaded = store.load_state("WI-ABORT")
    assert reloaded.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert reloaded.stages[Stage.TEST].status == StageStatus.FAILED

    # Also test custom deploy adapter returning DeployResult(succeeded=False) without raising.
    class _SoftFailDeploy:
        name = "soft_fail"

        @staticmethod
        def validate_options(raw: Any) -> dict[str, Any]:
            return dict(raw)

        @staticmethod
        def deploy(
            project_root: Path,
            options: Any,
            *,
            target: str | None = None,
            dry_run: bool = False,
        ) -> DeployResult:
            del project_root, options, target, dry_run
            return DeployResult(
                target="fw", host="dut", succeeded=False, summary="Bank unchanged"
            )

    verify_called = False

    class _SpyVerify:
        name = "spy"

        @staticmethod
        def validate_options(raw: Any) -> dict[str, Any]:
            return dict(raw)

        @staticmethod
        def verify(
            project_root: Path,
            options: Any,
            *,
            suite: str = "",
            dry_run: bool = False,
        ) -> VerifyResult:
            nonlocal verify_called
            del project_root, options, suite, dry_run
            verify_called = True
            return VerifyResult(suite="spy", passed=True)

    custom_reg = create_default_registry()
    custom_reg.register("deploy", "soft_fail", _SoftFailDeploy)
    custom_reg.register("verify", "spy", _SpyVerify)
    soft_cfg = DevflowConfig(
        project_root=tmp_path.resolve(),
        source=AdapterSectionConfig(adapter="git", enabled=False),
        build=AdapterSectionConfig(
            adapter="command",
            enabled=True,
            options={"build_cmd_template": "fw_build {profile}"},
        ),
        deploy=AdapterSectionConfig(adapter="soft_fail", enabled=True),
        verify=VerifyConfig(adapter="spy", enabled=True),
    )
    soft_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="built\n")]
    )
    soft_exec = ExecutionService(
        soft_cfg, store, custom_reg, runner=soft_runner, presenter=presenter
    )
    soft_outcome = soft_exec.pipeline()
    assert soft_outcome.succeeded is False
    assert soft_outcome.aborted_at == "deploy"
    assert soft_outcome.verify is None
    assert verify_called is False


def test_verify_multi_suite_selection_and_all_suites_aggregation(tmp_path: Path) -> None:
    netlab_scenarios = tmp_path / "netlab_repo" / "tests" / "scenarios"
    netlab_scenarios.mkdir(parents=True)
    api_repo = tmp_path / "api-validator"
    (api_repo / "tests" / "api").mkdir(parents=True)
    (api_repo / "tests" / "api" / "test_health.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )
    fw_art = tmp_path / "build" / "default" / "fw.bin"
    fw_art.parent.mkdir(parents=True, exist_ok=True)
    fw_art.write_bytes(b"FW")

    cfg = DevflowConfig(
        project_root=tmp_path.resolve(),
        project=ProjectConfig(name="multi-suite-fw", profile="default"),
        workflow=WorkflowConfig(state_dir=".devflow", require_approval=("analyze", "plan")),
        source=AdapterSectionConfig(adapter="git", enabled=False),
        build=AdapterSectionConfig(
            adapter="command",
            enabled=True,
            options={
                "build_cmd_template": "make {profile}",
                "artifact_template": "build/{profile}/fw.bin",
            },
        ),
        deploy=AdapterSectionConfig(adapter="noop", enabled=False),
        verify=VerifyConfig(
            adapter="netlab",
            default_suite="netlab",
            suites={
                "netlab": AdapterSectionConfig(
                    adapter="netlab",
                    enabled=True,
                    options={
                        "netlab_profile": "physical",
                        "scenario_root": "netlab_repo/tests/scenarios",
                        "use_sudo": "never",
                    },
                ),
                "api": AdapterSectionConfig(
                    adapter="pytest",
                    enabled=True,
                    options={
                        "cwd": "api-validator",
                        "test_root": "tests/api",
                        "use_sudo": "never",
                        "junit_xml": True,
                        "artifact_args": ["--html", "{evidence_dir}/api_report.html"],
                    },
                ),
                "disabled_extra": AdapterSectionConfig(
                    adapter="command",
                    enabled=False,
                    options={"cmd_template": "echo skip"},
                ),
            },
        ),
        report=AdapterSectionConfig(
            adapter="standard",
            enabled=True,
            options={"formats": ["markdown", "json"]},
        ),
    )

    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    wf = WorkflowService(cfg, store, presenter=presenter)
    wf.create_run("Multi-suite verification", run_id="WI-MULTI")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")

    junit_xml = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="3" failures="0" errors="0" skipped="0" time="0.45">
    <testcase classname="tests.api.test_health" name="test_ok" time="0.45" />
  </testsuite>
</testsuites>
"""

    def _multi_handler(argv: tuple[str, ...]) -> CommandResult:
        if "--artifact-dir" in argv:
            art_dir = Path(argv[argv.index("--artifact-dir") + 1])
            _write_scorecard(
                art_dir / "sc.json",
                test_id="TC-NL-01",
                verdict="PASS",
                summary="Netlab scenario passed",
            )
            _write_capture_manifest(art_dir, test_id="TC-NL-01")
            return CommandResult(argv=argv, returncode=0, stdout="1 passed\n")
        for arg in argv:
            if arg.startswith("--junitxml="):
                xml_path = Path(arg.split("=", 1)[1])
                xml_path.parent.mkdir(parents=True, exist_ok=True)
                xml_path.write_text(junit_xml, encoding="utf-8")
                return CommandResult(argv=argv, returncode=0, stdout="3 passed\n")
        return CommandResult(argv=argv, returncode=0, stdout="ok\n")

    runner = FakeCommandRunner(handler=_multi_handler)
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    report_svc = ReportService(cfg, store, registry, presenter=presenter)

    exec_svc.build()

    # 1. --suite api runs ONLY api suite.
    api_only = exec_svc.verify(suite="api")
    assert api_only.passed is True
    assert len(api_only.results) == 1
    assert api_only.results[0].suite == "api"
    assert api_only.results[0].total == 3
    assert len(runner.calls) == 2  # 1 build + 1 api pytest
    assert "--artifact-dir" not in runner.calls[1].argv
    assert any(arg.startswith("--junitxml=") for arg in runner.calls[1].argv)
    assert any("api_" in p for p in api_only.artifact_dirs)

    # 2. --all-suites runs both enabled suites sequentially (`netlab`, `api`) and skips disabled.
    before_all_calls = len(runner.calls)
    all_out = exec_svc.verify(all_suites=True)
    assert all_out.passed is True
    assert [r.suite for r in all_out.results] == ["netlab", "api"]
    assert len(runner.calls) - before_all_calls == 2
    assert "--artifact-dir" in runner.calls[before_all_calls].argv
    assert any(arg.startswith("--junitxml=") for arg in runner.calls[before_all_calls + 1].argv)
    assert len(all_out.evidence_paths) == 2
    assert len(all_out.artifact_dirs) == 2

    # 3. Generate Acceptance Report and verify both suites are aggregated in MD and JSON.
    report = report_svc.generate()
    assert report.overall_passed is True
    assert {v.suite for v in report.verifications} == {"netlab", "api"}

    md_text = Path(report.markdown_path or "").read_text(encoding="utf-8")
    assert "netlab" in md_text
    assert "api" in md_text
    assert "TC-NL-01" in md_text

    json_doc = json.loads(Path(report.json_path or "").read_text(encoding="utf-8"))
    assert json_doc["schema_version"] == 1
    assert {v["suite"] for v in json_doc["verifications"]} == {"netlab", "api"}

    # 4. If one suite fails in --all-suites, stage TEST is FAILED even if the other passed.
    def _one_fail_handler(argv: tuple[str, ...]) -> CommandResult:
        if "--artifact-dir" in argv:
            art_dir = Path(argv[argv.index("--artifact-dir") + 1])
            _write_scorecard(
                art_dir / "sc_fail.json",
                test_id="TC-NL-02",
                verdict="FAIL",
                summary="Packet drop above threshold",
            )
            return CommandResult(argv=argv, returncode=1, stdout="1 failed\n")
        for arg in argv:
            if arg.startswith("--junitxml="):
                xml_path = Path(arg.split("=", 1)[1])
                xml_path.parent.mkdir(parents=True, exist_ok=True)
                xml_path.write_text(junit_xml, encoding="utf-8")
                return CommandResult(argv=argv, returncode=0, stdout="3 passed\n")
        return CommandResult(argv=argv, returncode=0, stdout="ok\n")

    fail_exec = ExecutionService(
        cfg, store, registry, runner=FakeCommandRunner(handler=_one_fail_handler), presenter=presenter
    )
    mixed_out = fail_exec.verify(all_suites=True)
    assert mixed_out.passed is False
    assert [r.suite for r in mixed_out.results] == ["netlab", "api"]
    assert mixed_out.results[0].passed is False
    assert mixed_out.results[1].passed is True
    assert store.load_state("WI-MULTI").stages[Stage.TEST].status == StageStatus.FAILED


def test_workflow_service_lifecycle_and_stage_gate_validation(tmp_path: Path) -> None:
    cfg = _make_basic_config(tmp_path, deploy_enabled=False, deploy_adapter="noop")
    store = FileStateStore(tmp_path / ".devflow")
    presenter, _, _ = _make_presenter()
    wf = WorkflowService(cfg, store, presenter=presenter)

    with pytest.raises(ConfigError):
        wf.get_run()

    s1 = wf.create_run("First task", run_id="WI-001")
    s2 = wf.create_run("Second task", run_id="WI-002")
    assert [r.work_id for r in wf.list_runs()] == ["WI-001", "WI-002"]
    assert wf.get_run().work_id == s2.work_id

    switched = wf.use_run(s1.work_id)
    assert switched.work_id == "WI-001"
    assert wf.get_run().work_id == "WI-001"

    started = wf.start_stage("analyze", note="investigating")
    assert started.stages[Stage.ANALYZE].status == StageStatus.IN_PROGRESS

    # Cannot approve before submission.
    with pytest.raises(GateBlockedError):
        wf.approve_stage("analyze")

    # Empty requirements artifact blocks submit unless forced with reason.
    req_file = store.run_dir("WI-001") / "01_requirements.md"
    req_file.write_text("   \n", encoding="utf-8")
    with pytest.raises(GateBlockedError):
        wf.submit_stage("analyze")

    req_file.write_text("# Requirements\n\nRoot cause documented.\n", encoding="utf-8")
    submitted = wf.submit_stage("analyze", note="ready for review")
    assert submitted.stages[Stage.ANALYZE].status == StageStatus.AWAITING_APPROVAL

    approved = wf.approve_stage("analyze", reviewer="architect", note="lgtm")
    assert approved.stages[Stage.ANALYZE].status == StageStatus.APPROVED
    assert approved.stages[Stage.ANALYZE].approvals[0].reviewer == "architect"

    # Rejecting analyze marks downstream stages STALE if previously completed.
    wf.submit_stage("plan")
    wf.approve_stage("plan", reviewer="architect")
    with pytest.raises(GateBlockedError):
        wf.reject_stage("analyze", reason="   ")
    rejected = wf.reject_stage("analyze", reason="need packet capture evidence")
    assert rejected.stages[Stage.ANALYZE].status == StageStatus.IN_PROGRESS
    assert rejected.stages[Stage.PLAN].status == StageStatus.STALE

    # DEVELOP submit without build evidence fails unless forced with reason.
    with pytest.raises(GateBlockedError):
        wf.submit_stage("develop")
    forced_dev = wf.submit_stage("develop", force=True, reason="doc-only change")
    assert forced_dev.stages[Stage.DEVELOP].status == StageStatus.PASSED
    assert len(forced_dev.overrides) == 1


def test_build_with_triage_captures_findings_and_raw_output_even_on_failure(
    tmp_path: Path,
) -> None:
    triage_log = tmp_path / "build.log"
    triage_log.write_text(
        "src/router.c:18:5: error: undefined symbol 'rx_ring'\n"
        "src/router.c:25: warning: unused variable 'tmp'\n"
        "raw build context line\n",
        encoding="utf-8",
    )
    art = tmp_path / "build" / "default" / "app.bin"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_bytes(b"APP")

    cfg = _make_basic_config(
        tmp_path,
        deploy_enabled=False,
        deploy_adapter="noop",
        build_options={
            "build_cmd_template": "make {profile} {env_flag} {extra_args}",
            "clean_cmd_template": "make clean {profile}",
            "env_map": {"dev": "BUILD_ENV=dev"},
            "artifact_template": "build/{profile}/app.bin",
            "triage_log_path": "build.log",
        },
    )
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    WorkflowService(cfg, store, presenter=presenter).create_run(
        "Build triage capture", run_id="WI-TRIAGE"
    )

    # 1. Passing build with --clean --env dev --triage
    pass_runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="cleaned\n"),
            CommandResult(argv=(), returncode=0, stdout="built\n"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=pass_runner, presenter=presenter)
    out = exec_svc.build(clean=True, env_name="dev", triage=True, extra_args=["-j4"])
    assert out.succeeded is True
    assert len(out.triage_findings) == 2
    assert "raw build context line" in out.triage_raw_output
    assert out.triage_evidence_path is not None and Path(out.triage_evidence_path).is_file()

    triage_doc = json.loads(Path(out.triage_evidence_path).read_text(encoding="utf-8"))
    assert triage_doc["schema_version"] == 1
    assert len(triage_doc["findings"]) == 2
    assert "raw build context line" in triage_doc["raw_output"]

    # 2. Failing build with --triage still persists triage + FAILED state before re-raising.
    fail_runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=2, stderr="make: *** [all] Error 2")]
    )
    fail_exec = ExecutionService(cfg, store, registry, runner=fail_runner, presenter=presenter)
    with pytest.raises(ExecutionError):
        fail_exec.build(triage=True)

    reloaded = store.load_state("WI-TRIAGE")
    assert reloaded.stages[Stage.DEVELOP].status == StageStatus.FAILED
    triage_files = sorted(store.evidence_dir("WI-TRIAGE").glob("triage_*.json"))
    assert len(triage_files) == 2


def test_deploy_disabled_skips_state_and_enabled_deploy_invalidates_test_to_stale(
    tmp_path: Path,
) -> None:
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()

    # 1. Disabled deploy does NOT mutate TEST/REPORT or write deploy evidence.
    disabled_cfg = _make_basic_config(tmp_path, deploy_enabled=False, deploy_adapter="noop")
    wf = WorkflowService(disabled_cfg, store, presenter=presenter)
    wf.create_run("Disabled deploy guard", run_id="WI-DEP-OFF")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")

    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="built\n"),
            CommandResult(argv=(), returncode=0, stdout="verified\n"),
        ]
    )
    exec_disabled = ExecutionService(
        disabled_cfg, store, registry, runner=runner, presenter=presenter
    )
    rep_disabled = ReportService(disabled_cfg, store, registry, presenter=presenter)
    exec_disabled.build()
    exec_disabled.verify()
    rep_disabled.generate()

    skipped = exec_disabled.deploy()
    assert skipped.succeeded is True
    assert skipped.evidence_path is None
    assert not list(store.evidence_dir("WI-DEP-OFF").glob("deploy_*.json"))
    after_skip = store.load_state("WI-DEP-OFF")
    assert after_skip.stages[Stage.TEST].status == StageStatus.PASSED
    assert after_skip.stages[Stage.REPORT].status == StageStatus.PASSED

    # 2. Enabled deploy on fresh run sets TEST=IN_PROGRESS (never PASSED) and blocks report.
    enabled_cfg = _make_basic_config(tmp_path, deploy_enabled=True, deploy_adapter="command")
    wf2 = WorkflowService(enabled_cfg, store, presenter=presenter)
    wf2.create_run("Enabled deploy transitions", run_id="WI-DEP-ON")
    wf2.submit_stage(Stage.ANALYZE)
    wf2.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf2.submit_stage(Stage.PLAN)
    wf2.approve_stage(Stage.PLAN, reviewer="lead")

    runner2 = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="built\n"),
            CommandResult(argv=(), returncode=0, stdout="deployed-1\n"),
            CommandResult(argv=(), returncode=0, stdout="verified\n"),
            CommandResult(argv=(), returncode=0, stdout="deployed-2\n"),
        ]
    )
    exec_enabled = ExecutionService(
        enabled_cfg, store, registry, runner=runner2, presenter=presenter
    )
    rep_enabled = ReportService(enabled_cfg, store, registry, presenter=presenter)

    exec_enabled.build()
    exec_enabled.deploy(image=str(tmp_path / "build" / "default" / "app.bin"))
    mid_state = store.load_state("WI-DEP-ON")
    assert mid_state.stages[Stage.TEST].status == StageStatus.IN_PROGRESS
    with pytest.raises(GateBlockedError):
        rep_enabled.generate()

    # After verify passes and report is generated, a new deploy marks BOTH TEST & REPORT STALE.
    exec_enabled.verify()
    assert rep_enabled.generate().overall_passed is True
    exec_enabled.deploy(image=str(tmp_path / "build" / "default" / "app.bin"))
    re_deployed = store.load_state("WI-DEP-ON")
    assert re_deployed.stages[Stage.TEST].status == StageStatus.STALE
    assert re_deployed.stages[Stage.REPORT].status == StageStatus.STALE
    with pytest.raises(GateBlockedError):
        rep_enabled.generate()


def test_report_overall_passed_requires_verifications_and_no_unsatisfied_forced_overrides(
    tmp_path: Path,
) -> None:
    cfg = _make_basic_config(tmp_path, deploy_enabled=False, deploy_adapter="noop")
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    wf = WorkflowService(cfg, store, presenter=presenter)
    rep_svc = ReportService(cfg, store, registry, presenter=presenter)

    # Case A: Empty verifications (TEST forced without verify) -> overall_passed MUST be False.
    wf.create_run("Empty verifications guard", run_id="WI-NO-VER")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")
    wf.submit_stage(Stage.DEVELOP, force=True, reason="manual dev")
    wf.submit_stage(Stage.TEST, force=True, reason="manual qa")
    rep_empty = rep_svc.generate()
    assert rep_empty.verifications == ()
    assert rep_empty.overall_passed is False

    # Case B: Forced ANALYZE approval bypass -> overall_passed False until approved.
    wf.create_run("Forced analyze guard", run_id="WI-FORCE-AN")
    wf.submit_stage(Stage.ANALYZE, force=True, reason="skip initial signoff")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")
    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="built\n"),
            CommandResult(argv=(), returncode=0, stdout="verified\n"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    exec_svc.build()
    exec_svc.verify()
    rep_unapproved = rep_svc.generate()
    assert rep_unapproved.overall_passed is False

    # Approving ANALYZE satisfies the forced approval override -> overall_passed True.
    wf.approve_stage(Stage.ANALYZE, reviewer="architect")
    rep_approved = rep_svc.generate()
    assert rep_approved.overall_passed is True

    # Case C: Forced DEVELOP without passing build evidence -> overall_passed False.
    wf.create_run("Forced develop guard", run_id="WI-FORCE-DEV")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")
    wf.submit_stage(Stage.DEVELOP, force=True, reason="skip build")
    runner_c = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="verified\n")]
    )
    ExecutionService(cfg, store, registry, runner=runner_c, presenter=presenter).verify()
    rep_forced_dev = rep_svc.generate()
    assert rep_forced_dev.overall_passed is False


def test_deploy_does_not_fall_back_to_stale_artifact_after_failed_build(
    tmp_path: Path,
) -> None:
    cfg = _make_basic_config(
        tmp_path,
        deploy_enabled=True,
        deploy_adapter="netlab_dut",
        deploy_options={"netlab_profile": "physical", "use_sudo": "never"},
    )
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    WorkflowService(cfg, store, presenter=presenter).create_run(
        "Failed build artifact guard", run_id="WI-BAD-ART"
    )

    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="build-1 ok\n"),
            CommandResult(argv=(), returncode=2, stderr="compile error"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    assert exec_svc.build().succeeded is True
    with pytest.raises(ExecutionError):
        exec_svc.build()

    # Latest build failed -> deploy() without explicit image must NOT flash build-1's artifact.
    with pytest.raises(ConfigError, match="Firmware image path is required"):
        exec_svc.deploy()


def test_verify_probe_and_stats_preserve_test_stage_and_scenario_verifications(
    tmp_path: Path,
) -> None:
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    fw_art = tmp_path / "build" / "default" / "app.bin"
    fw_art.parent.mkdir(parents=True, exist_ok=True)
    fw_art.write_bytes(b"APP")

    cfg = DevflowConfig(
        project_root=tmp_path.resolve(),
        project=ProjectConfig(name="diag-guard", profile="default"),
        workflow=WorkflowConfig(state_dir=".devflow", require_approval=("analyze", "plan")),
        source=AdapterSectionConfig(adapter="git", enabled=False),
        build=AdapterSectionConfig(
            adapter="command",
            enabled=True,
            options={
                "build_cmd_template": "make {profile}",
                "artifact_template": "build/{profile}/app.bin",
            },
        ),
        deploy=AdapterSectionConfig(adapter="noop", enabled=False),
        verify=VerifyConfig(
            adapter="netlab",
            enabled=True,
            options={
                "netlab_profile": "physical",
                "scenario_root": "scenarios",
                "use_sudo": "never",
            },
        ),
        report=AdapterSectionConfig(
            adapter="standard",
            enabled=True,
            options={"formats": ["markdown", "json"]},
        ),
    )

    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    wf = WorkflowService(cfg, store, presenter=presenter)
    wf.create_run("Diagnostic probe vs scenario", run_id="WI-DIAG")
    wf.submit_stage(Stage.ANALYZE)
    wf.approve_stage(Stage.ANALYZE, reviewer="lead")
    wf.submit_stage(Stage.PLAN)
    wf.approve_stage(Stage.PLAN, reviewer="lead")

    probe_ok = json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "probe": {"reachable": True, "hostname": "dut", "os_name": "Linux"},
            "boot_state": {"active_bank": "bank_a", "sequence": "10"},
        }
    )
    probe_fail = json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "probe": {"reachable": False, "hostname": "dut", "os_name": "Linux"},
            "boot_state": {"active_bank": "bank_a", "sequence": "10"},
        }
    )
    stats_ok = json.dumps(
        {
            "schema_version": 1,
            "ok": True,
            "telemetry": {"uptime": "10.0 2.0"},
            "boot_state": {"active_bank": "bank_a", "sequence": "10"},
        }
    )

    def _handler(argv: tuple[str, ...]) -> CommandResult:
        if "--artifact-dir" in argv:
            art_dir = Path(argv[argv.index("--artifact-dir") + 1])
            _write_scorecard(
                art_dir / "sc.json",
                test_id="TC-DIAG-01",
                verdict="PASS",
                summary="Scenario passed",
            )
            return CommandResult(argv=argv, returncode=0, stdout="1 passed\n")
        if "probe" in argv:
            return CommandResult(argv=argv, returncode=0, stdout=probe_ok)
        if "status" in argv:
            return CommandResult(argv=argv, returncode=0, stdout=stats_ok)
        return CommandResult(argv=argv, returncode=0, stdout="ok\n")

    exec_svc = ExecutionService(
        cfg, store, registry, runner=FakeCommandRunner(handler=_handler), presenter=presenter
    )
    rep_svc = ReportService(cfg, store, registry, presenter=presenter)

    # 1. Probe and stats on fresh run must NOT mark Stage.TEST as PASSED.
    probe_out = exec_svc.verify(mode="probe")
    stats_out = exec_svc.verify(mode="stats")
    assert probe_out.passed is True
    assert stats_out.passed is True
    assert any("probe_" in p for p in probe_out.evidence_paths)
    assert any("stats_" in p for p in stats_out.evidence_paths)
    assert store.load_state("WI-DIAG").stages[Stage.TEST].status == StageStatus.PENDING
    with pytest.raises(GateBlockedError):
        rep_svc.generate()

    # 2. Build + scenario verify -> TEST passes; subsequent failed probe must NOT clobber report.
    exec_svc.build()
    scen_out = exec_svc.verify(mode="scenario")
    assert scen_out.passed is True
    assert store.load_state("WI-DIAG").stages[Stage.TEST].status == StageStatus.PASSED

    fail_probe_exec = ExecutionService(
        cfg,
        store,
        registry,
        runner=FakeCommandRunner(
            responses=[CommandResult(argv=(), returncode=0, stdout=probe_fail)]
        ),
        presenter=presenter,
    )
    failed_probe = fail_probe_exec.verify(mode="probe")
    assert failed_probe.passed is False
    assert store.load_state("WI-DIAG").stages[Stage.TEST].status == StageStatus.PASSED

    report = rep_svc.generate()
    assert report.overall_passed is True
    assert len(report.verifications) == 1
    assert report.verifications[0].suite == "default"
    assert report.verifications[0].passed is True
    md_text = Path(report.markdown_path or "").read_text(encoding="utf-8")
    assert "evidence/probe_" in md_text
    assert "evidence/stats_" in md_text


def test_status_propagates_config_error_while_warning_on_dut_connectivity_error(
    tmp_path: Path,
) -> None:
    cfg = DevflowConfig(
        project_root=tmp_path.resolve(),
        source=AdapterSectionConfig(adapter="git", enabled=False),
        verify=VerifyConfig(
            adapter="netlab",
            enabled=True,
            options={"netlab_profile": "physical", "use_sudo": "never"},
        ),
    )
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, err_stream = _make_presenter()

    conn_fail_runner = FakeCommandRunner(
        responses=[
            CommandResult(
                argv=(),
                returncode=4,
                stdout=json.dumps(
                    {
                        "schema_version": 1,
                        "ok": False,
                        "error": {"kind": "connectivity", "message": "DUT unreachable"},
                    }
                ),
            )
        ]
    )
    exec_svc = ExecutionService(
        cfg, store, registry, runner=conn_fail_runner, presenter=presenter
    )

    # Conflicting netns + host_net=True raises ConfigError and MUST NOT be swallowed.
    with pytest.raises(ConfigError, match="Cannot specify both"):
        exec_svc.status(netns="ns-pc", host_net=True)

    # ConnectivityError during probe warns and populates probe_error without crashing status.
    st = exec_svc.status(netns="ns-pc")
    assert st.dut_probe is None
    assert "DUT unreachable" in st.probe_error
    assert "DUT probe unavailable" in err_stream.getvalue()


def test_application_layering_and_ascii_purity() -> None:
    app_dir = Path("/home/dddat/workspace/devflow/src/devflow/application")
    report_adapter = Path("/home/dddat/workspace/devflow/src/devflow/adapters/report_standard.py")
    test_file = Path(__file__)

    allowed_devflow_prefixes = (
        "devflow.domain",
        "devflow.ports",
        "devflow.config",
        "devflow.adapters.registry",
        "devflow.application",
    )
    forbidden_names = {"argparse", "print"}

    for py_path in sorted(app_dir.glob("*.py")):
        source = py_path.read_text(encoding="utf-8")
        assert source.isascii(), f"Non-ASCII character found in {py_path}"
        tree = ast.parse(source, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in forbidden_names
                    if alias.name.startswith("devflow"):
                        assert alias.name.startswith(allowed_devflow_prefixes), (
                            f"Forbidden import {alias.name} in {py_path}"
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module not in forbidden_names
                if node.module.startswith("devflow"):
                    assert node.module.startswith(allowed_devflow_prefixes), (
                        f"Forbidden import {node.module} in {py_path}"
                    )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", f"Direct print() call in {py_path}"

    assert report_adapter.read_text(encoding="utf-8").isascii()
    assert test_file.read_text(encoding="utf-8").isascii()


def test_submit_stage_develop_blocks_when_latest_build_failed_even_after_start_stage(
    tmp_path: Path,
) -> None:
    cfg = _make_basic_config(tmp_path, deploy_enabled=False, deploy_adapter="noop")
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()

    wf = WorkflowService(cfg, store, presenter=presenter)
    wf.create_run("Latest build gate check", run_id="WI-DEV-LATEST")

    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="build-1 ok\n"),
            CommandResult(argv=(), returncode=2, stderr="compile failed"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)

    assert exec_svc.build().succeeded is True
    with pytest.raises(ExecutionError):
        exec_svc.build()
    assert store.load_state("WI-DEV-LATEST").stages[Stage.DEVELOP].status == StageStatus.FAILED

    # Even after start_stage(DEVELOP) resets status to IN_PROGRESS, latest build failed -> blocked!
    wf.start_stage(Stage.DEVELOP)
    assert store.load_state("WI-DEV-LATEST").stages[Stage.DEVELOP].status == StageStatus.IN_PROGRESS
    with pytest.raises(GateBlockedError, match="build"):
        wf.submit_stage(Stage.DEVELOP)


def test_submit_stage_test_blocks_when_deploy_occurred_after_latest_passing_verify(
    tmp_path: Path,
) -> None:
    cfg = _make_basic_config(tmp_path, deploy_enabled=True, deploy_adapter="command")
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()

    wf = WorkflowService(cfg, store, presenter=presenter)
    wf.create_run("Deploy invalidates verify check", run_id="WI-TEST-DEPLOY")

    runner = FakeCommandRunner(
        responses=[
            CommandResult(argv=(), returncode=0, stdout="build ok\n"),
            CommandResult(argv=(), returncode=0, stdout="verify-1 ok\n"),
            CommandResult(argv=(), returncode=1, stderr="flash failed"),
            CommandResult(argv=(), returncode=0, stdout="deploy-2 ok\n"),
            CommandResult(argv=(), returncode=0, stdout="verify-2 ok\n"),
        ]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)
    image_path = str(tmp_path / "build" / "default" / "app.bin")

    exec_svc.build()
    exec_svc.verify()

    # Case A: passing verify -> failing deploy -> start_stage(TEST) -> submit_stage(TEST) blocked!
    with pytest.raises(ExecutionError):
        exec_svc.deploy(image=image_path)
    wf.start_stage(Stage.TEST)
    with pytest.raises(GateBlockedError, match="deploy"):
        wf.submit_stage(Stage.TEST)

    # Case B: newer passing deploy without fresh verify -> start_stage(TEST) -> submit_stage(TEST) blocked!
    exec_svc.deploy(image=image_path)
    wf.start_stage(Stage.TEST)
    with pytest.raises(GateBlockedError, match="deploy"):
        wf.submit_stage(Stage.TEST)

    # Fresh passing verify after deploy unblocks submit_stage(TEST).
    exec_svc.verify()
    submitted = wf.submit_stage(Stage.TEST)
    assert submitted.stages[Stage.TEST].status == StageStatus.PASSED


def test_adhoc_verify_with_artifact_args_allocates_adhoc_evidence_dir(
    tmp_path: Path,
) -> None:
    api_dir = tmp_path / "api-validator"
    (api_dir / "tests" / "api" / "service").mkdir(parents=True)
    cfg = DevflowConfig(
        schema_version=1,
        project_root=tmp_path,
        project=ProjectConfig(name="demo"),
        workflow=WorkflowConfig(state_dir=".devflow"),
        verify=VerifyConfig(
            default_suite="api",
            suites={
                "api": AdapterSectionConfig(
                    adapter="pytest",
                    enabled=True,
                    options={
                        "cwd": str(api_dir),
                        "pytest_bin": "pytest",
                        "test_root": "tests/api",
                        "default_args": ["-m", "api"],
                        "junit_xml": True,
                        "artifact_args": [
                            "--html",
                            "{evidence_dir}/api_report.html",
                            "--pcap-dir",
                            "{evidence_dir}/pcap",
                        ],
                    },
                )
            },
        ),
    )
    store = FileStateStore(tmp_path / ".devflow")
    registry = create_default_registry()
    presenter, _, _ = _make_presenter()
    runner = FakeCommandRunner(
        responses=[CommandResult(argv=(), returncode=0, stdout="2 passed in 0.10s\n")]
    )
    exec_svc = ExecutionService(cfg, store, registry, runner=runner, presenter=presenter)

    assert store.get_active_run_id() is None
    outcome = exec_svc.verify(suite="api", scenario="tests/api/service/")
    assert outcome.run_id is None
    assert outcome.passed is True
    assert len(outcome.artifact_dirs) == 1
    adhoc_dir = Path(outcome.artifact_dirs[0])
    assert adhoc_dir.parent == tmp_path / ".devflow" / "adhoc"
    assert adhoc_dir.is_dir()
    assert not (tmp_path / ".devflow" / "runs").exists()

    argv = runner.calls[0].argv
    assert f"--junitxml={adhoc_dir / 'junit.xml'}" in argv
    assert str(adhoc_dir / "api_report.html") in argv
    assert str(adhoc_dir / "pcap") in argv
