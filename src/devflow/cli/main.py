"""Thin CLI entrypoint (`devflow`), init presets, schema introspection, and exit mapping."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from importlib import resources
import os
from pathlib import Path
import sys
import time
from typing import Any, NoReturn, TextIO

import yaml

from devflow import __version__
from devflow.adapters import AdapterRegistry, create_default_registry
from devflow.application import ExecutionService, ReportService, WorkflowService
from devflow.config import load_devflow_config
from devflow.domain.exceptions import (
    CommandError,
    ConfigError,
    DevflowError,
    ExitCode,
)
from devflow.domain.stages import STAGE_ORDER, Stage, StageStatus
from devflow.infra import (
    DryRunRunner,
    FileStateStore,
    LocalRunner,
    append_event,
    compute_metrics,
    probe_git_fingerprint,
    read_events,
    tee_output_to_file,
)
from devflow.ports.presenter import ConsolePresenter
from devflow.ports.runner import CommandRunner
from devflow.presentation import create_presenter

_SCHEMA_VERSION = 1
_PRESET_NAMES: tuple[str, ...] = (
    "generic",
    "python",
    "firmware-netlab",
    "firmware-suite",
)


class _CliUsageError(ConfigError):
    """Raised when CLI argument parsing fails."""


class _DevflowArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass converting CLI syntax errors into ``_CliUsageError``."""

    def error(self, message: str) -> NoReturn:
        raise _CliUsageError(message)


def _preset_payload(preset: str) -> dict[str, Any]:
    if preset not in _PRESET_NAMES:
        raise ConfigError(
            f"Unknown preset '{preset}'; expected one of {', '.join(_PRESET_NAMES)}."
        )

    base: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "project": {
            "name": "sample-project",
            "profile": "default",
            "description": "5-stage development workflow project",
        },
        "workflow": {
            "state_dir": ".devflow",
            "require_approval": ["analyze", "plan"],
        },
        "source": {
            "adapter": "git",
            "enabled": True,
            "options": {"repo_path": "."},
        },
        "build": {
            "adapter": "command",
            "enabled": True,
            "options": {
                "cwd": ".",
                "default_profile": "default",
                "clean_cmd_template": "make clean",
                "build_cmd_template": "make {profile}",
            },
        },
        "deploy": {
            "adapter": "noop",
            "enabled": False,
            "options": {},
        },
        "verify": {
            "adapter": "command",
            "enabled": True,
            "options": {
                "cwd": ".",
                "cmd_template": "pytest -q",
            },
            "default_suite": "",
            "suites": {},
        },
        "report": {
            "adapter": "standard",
            "enabled": True,
            "options": {
                "formats": ["markdown", "json"],
            },
        },
    }

    if preset == "generic":
        return base

    if preset == "python":
        base["project"] = {
            "name": "python-service",
            "profile": "default",
            "description": "Python service or library 5-stage workflow",
        }
        base["build"]["options"] = {
            "cwd": ".",
            "default_profile": "default",
            "clean_cmd_template": "rm -rf build dist",
            "build_cmd_template": "python3 -m compileall -q src",
        }
        base["verify"] = {
            "adapter": "pytest",
            "enabled": True,
            "options": {
                "pytest_bin": "pytest",
                "cwd": ".",
                "test_root": "tests",
                "default_args": ["-q"],
                "junit_xml": True,
            },
            "default_suite": "",
            "suites": {},
        }
        return base

    # Shared firmware base for firmware-netlab and firmware-suite presets.
    base["project"] = {
        "name": "gateway-firmware",
        "profile": preset,
        "description": "Firmware build and target DUT verification workflow",
    }
    base["source"]["options"] = {"repo_path": "../firmware-repo"}
    base["build"] = {
        "adapter": "remote_ssh",
        "enabled": True,
        "options": {
            "host": "build-host.example.invalid",
            "port": 22,
            "user": "builder",
            "remote_source_dir": "/opt/workspace/firmware",
            "default_profile": "default",
            "clean_cmd_template": "make PROFILE={profile} clean",
            "build_cmd_template": "make PROFILE={profile} {env_flag} {extra_args}",
            "fetch_mode": "local_mount",
            "local_artifact_template": "../firmware-repo/targets/{profile}/firmware_update.img",
        },
    }
    base["deploy"] = {
        "adapter": "netlab_dut",
        "enabled": True,
        "options": {
            "netlab_profile": "physical",
            "netlab_work_dir": "../netlab",
            "default_netns": "ns-pc",
            "use_sudo": "auto",
            "http_port": 8088,
            "reboot_timeout_s": 180.0,
        },
    }

    netlab_suite_options: dict[str, Any] = {
        "netlab_profile": "physical",
        "netlab_work_dir": "../netlab",
        "default_netns": "ns-pc",
        "scenario_root": "../netlab/tests/scenarios",
        "use_sudo": "auto",
    }

    if preset == "firmware-netlab":
        base["verify"] = {
            "adapter": "netlab",
            "enabled": True,
            "options": netlab_suite_options,
            "default_suite": "",
            "suites": {},
        }
        return base

    # firmware-suite: multi-suite network-lab + API validator
    base["verify"] = {
        "adapter": "netlab",
        "enabled": True,
        "options": {},
        "default_suite": "netlab",
        "suites": {
            "netlab": {
                "adapter": "netlab",
                "enabled": True,
                "options": netlab_suite_options,
            },
            "api": {
                "adapter": "pytest",
                "enabled": True,
                "options": {
                    "cwd": "../api-validator",
                    "pytest_bin": "../api-validator/.venv/bin/pytest",
                    "test_root": "tests/api",
                    "default_args": ["-m", "api", "--profile", "dut.local"],
                    "netns_arg": "--netns",
                    "host_net_arg": "--no-netns",
                    "default_netns": "ns-pc",
                    "use_sudo": "auto",
                    "junit_xml": True,
                    "artifact_args": [
                        "--html",
                        "{evidence_dir}/api_report.html",
                        "--self-contained-html",
                    ],
                },
            },
        },
    }
    return base


def _build_schema_catalog() -> dict[str, Any]:
    return {
        "schema_version": _SCHEMA_VERSION,
        "tool": "devflow",
        "version": __version__,
        "stages": [stage.value for stage in STAGE_ORDER],
        "stage_statuses": [status.value for status in StageStatus],
        "presets": list(_PRESET_NAMES),
        "exit_codes": {
            str(int(ExitCode.SUCCESS)): "Success",
            str(int(ExitCode.EXECUTION_ERROR)): (
                "Execution failure (build, deploy, verify, or unexpected runtime error)"
            ),
            str(int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR)): (
                "Configuration, privilege, or CLI usage error"
            ),
            str(int(ExitCode.GATE_BLOCKED)): (
                "Workflow gate blocked or human approval required"
            ),
            str(int(ExitCode.CONNECTIVITY_ERROR)): (
                "Target or remote host unreachable or authentication error"
            ),
        },
        "global_flags": [
            "--config",
            "--project-root",
            "--run",
            "--actor",
            "--json",
            "--no-color",
            "--dry-run/-n",
            "--verbose/-v",
            "--log-file/-l",
        ],
        "commands": {
            "init": {
                "summary": "Generate a starter devflow.yaml configuration and AGENTS.md template from a preset.",
                "options": ["--preset", "--force", "--no-agents"],
            },
            "run": {
                "summary": "Manage work-item runs and active run pointer.",
                "subcommands": {
                    "create": {"args": ["title"], "options": ["--id"]},
                    "list": {"args": [], "options": []},
                    "use": {"args": ["run_id"], "options": []},
                    "show": {"args": ["[run_id]"], "options": []},
                },
            },
            "stage": {
                "summary": "Transition workflow stage gates and approvals.",
                "subcommands": {
                    "start": {"args": ["stage"], "options": ["--note"]},
                    "submit": {
                        "args": ["stage"],
                        "options": ["--artifact", "--note", "--force", "--reason"],
                    },
                    "approve": {"args": ["stage"], "options": ["--by", "--note"]},
                    "reject": {"args": ["stage"], "options": ["--reason"]},
                },
            },
            "status": {
                "summary": "Inspect workspace source status, run state, and optional DUT probe.",
                "options": ["--netns", "--host-net"],
            },
            "git": {
                "summary": (
                    "Execute a git command against the configured source repository "
                    "(remote SSH when prefer_remote=true or --remote is passed, otherwise local)."
                ),
                "args": ["-- <git_args...>"],
                "options": ["--repo", "--remote", "--local", "--allow-destructive"],
            },
            "build": {
                "summary": "Execute configured build adapter and record build/triage evidence.",
                "options": ["--profile", "--clean", "--env", "--triage", "--extra"],
            },
            "deploy": {
                "aliases": ["upgrade"],
                "summary": "Deploy built artifacts or upgrade target DUT.",
                "options": [
                    "--image",
                    "--no-reboot",
                    "--allow-same-bank",
                    "--timeout",
                    "--port",
                    "--netns",
                    "--host-net",
                    "--extra",
                ],
            },
            "verify": {
                "summary": "Execute verification suites, probes, or stats collection.",
                "options": [
                    "--suite",
                    "--all-suites",
                    "--probe",
                    "--stats",
                    "--scenario",
                    "--netns",
                    "--host-net",
                    "--extra",
                ],
            },
            "pipeline": {
                "summary": "Run status -> build -> deploy -> verify sequence.",
                "options": [
                    "--profile",
                    "--clean",
                    "--env",
                    "--triage",
                    "--skip-deploy",
                    "--image",
                    "--allow-same-bank",
                    "--suite",
                    "--all-suites",
                    "--scenario",
                    "--netns",
                    "--host-net",
                    "--extra",
                ],
            },
            "report": {
                "summary": "Generate acceptance reports after enforcing stage gates.",
                "subcommands": {
                    "generate": {
                        "args": [],
                        "options": ["--output", "--format", "--force", "--reason", "--by"],
                    }
                },
            },
            "metrics": {
                "summary": "Summarize workflow event log metrics, retry counts, timings, and git drift.",
                "args": ["[run_id]"],
                "options": ["--all"],
            },
            "schema": {
                "summary": "Emit machine-readable schema version, stages, exit codes, and command catalog.",
                "options": [],
            },
        },
    }


def _add_global_flags(
    target: argparse.ArgumentParser,
    *,
    suppress_defaults: bool,
) -> None:
    def _opt_default(val: Any) -> Any:
        return argparse.SUPPRESS if suppress_defaults else val

    target.add_argument(
        "--config",
        default=_opt_default(None),
        metavar="PATH",
        help="Override devflow.yaml config file path.",
    )
    target.add_argument(
        "--project-root",
        default=_opt_default(None),
        metavar="DIR",
        help="Override project root directory (default: current working directory).",
    )
    target.add_argument(
        "--run",
        default=_opt_default(None),
        metavar="ID",
        help="Target specific run ID instead of active run.",
    )
    target.add_argument(
        "--actor",
        default=_opt_default(None),
        metavar="NAME",
        help="Actor label recorded in events.jsonl (defaults to DEVFLOW_ACTOR env var).",
    )
    target.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=_opt_default(False),
        help="Emit a single valid JSON document on stdout.",
    )
    target.add_argument(
        "--no-color",
        dest="no_color",
        action="store_true",
        default=_opt_default(False),
        help="Disable ANSI colors in terminal output.",
    )
    target.add_argument(
        "-n",
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=_opt_default(False),
        help="Preview commands without side effects.",
    )
    target.add_argument(
        "-v",
        "--verbose",
        dest="verbose",
        action="store_true",
        default=_opt_default(False),
        help="Emit verbose diagnostic output.",
    )
    target.add_argument(
        "-l",
        "--log-file",
        dest="log_file",
        default=_opt_default(None),
        metavar="PATH",
        help="Write ANSI-stripped stdout/stderr transcript to PATH.",
    )


def _add_netns_flags(target: argparse.ArgumentParser) -> None:
    ns_grp = target.add_mutually_exclusive_group()
    ns_grp.add_argument(
        "--netns",
        default=None,
        help="Execute operation inside network namespace NETNS.",
    )
    ns_grp.add_argument(
        "--host-net",
        dest="host_net",
        action="store_true",
        default=False,
        help="Execute operation on host network instead of default namespace.",
    )


def _normalize_stage_arg(raw: str) -> str:
    return raw.strip().lower()


def _build_parser() -> _DevflowArgumentParser:
    parser = _DevflowArgumentParser(
        prog="devflow",
        description="Standalone 5-stage development workflow toolkit.",
    )
    _add_global_flags(parser, suppress_defaults=False)

    global_parent = _DevflowArgumentParser(add_help=False)
    _add_global_flags(global_parent, suppress_defaults=True)

    sub = parser.add_subparsers(
        dest="command",
        required=True,
        parser_class=_DevflowArgumentParser,
    )

    p_init = sub.add_parser(
        "init",
        parents=[global_parent],
        help="Create a starter devflow.yaml file from a preset.",
    )
    p_init.add_argument(
        "--preset",
        choices=_PRESET_NAMES,
        default="generic",
        help="Configuration preset to generate (default: generic).",
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing devflow.yaml (and AGENTS.md if present).",
    )
    p_init.add_argument(
        "--no-agents",
        dest="no_agents",
        action="store_true",
        default=False,
        help="Skip generating the AGENTS.md workflow template.",
    )

    p_run = sub.add_parser(
        "run",
        parents=[global_parent],
        help="Create, list, activate, or inspect work-item runs.",
    )
    run_sub = p_run.add_subparsers(
        dest="run_action",
        required=True,
        parser_class=_DevflowArgumentParser,
    )
    p_run_create = run_sub.add_parser(
        "create",
        parents=[global_parent],
        help="Create and activate a new work-item run.",
    )
    p_run_create.add_argument("title", help="Short descriptive title for the work item.")
    p_run_create.add_argument("--id", dest="run_id", default=None, help="Explicit run ID.")

    run_sub.add_parser(
        "list",
        parents=[global_parent],
        help="List all persisted work-item runs.",
    )

    p_run_use = run_sub.add_parser(
        "use",
        parents=[global_parent],
        help="Set the active work-item run.",
    )
    p_run_use.add_argument("run_id", help="Run ID to activate.")

    p_run_show = run_sub.add_parser(
        "show",
        parents=[global_parent],
        help="Inspect a work-item run state.",
    )
    p_run_show.add_argument(
        "run_id",
        nargs="?",
        default=None,
        help="Run ID to show (defaults to --run or active run).",
    )

    stage_choices = tuple(stage.value for stage in STAGE_ORDER)
    p_stage = sub.add_parser(
        "stage",
        parents=[global_parent],
        help="Start, submit, approve, or reject workflow stages.",
    )
    stage_sub = p_stage.add_subparsers(
        dest="stage_action",
        required=True,
        parser_class=_DevflowArgumentParser,
    )

    p_stage_start = stage_sub.add_parser(
        "start",
        parents=[global_parent],
        help="Mark a stage as in_progress.",
    )
    p_stage_start.add_argument("stage", type=_normalize_stage_arg, choices=stage_choices)
    p_stage_start.add_argument("--note", default="", help="Optional stage note.")

    p_stage_submit = stage_sub.add_parser(
        "submit",
        parents=[global_parent],
        help="Submit a stage for approval or mark passed.",
    )
    p_stage_submit.add_argument("stage", type=_normalize_stage_arg, choices=stage_choices)
    p_stage_submit.add_argument("--artifact", default=None, help="Path to stage artifact.")
    p_stage_submit.add_argument("--note", default="", help="Optional submission note.")
    p_stage_submit.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Force stage submission past missing gates (requires --reason).",
    )
    p_stage_submit.add_argument("--reason", default="", help="Override reason when --force is set.")

    p_stage_approve = stage_sub.add_parser(
        "approve",
        parents=[global_parent],
        help="Approve a submitted stage.",
    )
    p_stage_approve.add_argument("stage", type=_normalize_stage_arg, choices=stage_choices)
    p_stage_approve.add_argument("--by", default="", help="Reviewer name or identifier.")
    p_stage_approve.add_argument("--note", default="", help="Optional approval note.")

    p_stage_reject = stage_sub.add_parser(
        "reject",
        parents=[global_parent],
        help="Reject a stage back to in_progress and mark downstream stages stale.",
    )
    p_stage_reject.add_argument("stage", type=_normalize_stage_arg, choices=stage_choices)
    p_stage_reject.add_argument("--reason", required=True, help="Mandatory rejection reason.")

    p_status = sub.add_parser(
        "status",
        parents=[global_parent],
        help="Inspect source workspace, active run state, and optional DUT probe.",
    )
    _add_netns_flags(p_status)

    p_git = sub.add_parser(
        "git",
        parents=[global_parent],
        help="Run a git command on the configured source repository (remote SSH or local).",
    )
    p_git.add_argument(
        "--repo",
        default=None,
        help="Named repository under source.options.repos (defaults to primary source repo).",
    )
    git_target_grp = p_git.add_mutually_exclusive_group()
    git_target_grp.add_argument(
        "--remote",
        dest="git_remote",
        action="store_true",
        default=False,
        help="Force execution on the remote SSH repository.",
    )
    git_target_grp.add_argument(
        "--local",
        dest="git_local",
        action="store_true",
        default=False,
        help="Force execution on the local repository path.",
    )
    p_git.add_argument(
        "--allow-destructive",
        dest="allow_destructive",
        action="store_true",
        default=False,
        help=(
            "Allow potentially destructive git commands (reset --hard, checkout --, "
            "restore, clean -f, push --force, commit --amend, branch -D, rebase)."
        ),
    )
    p_git.add_argument(
        "git_args",
        nargs=argparse.REMAINDER,
        metavar="GIT_ARGS",
        help="Git subcommand and arguments (use '--' before git flags, e.g. devflow git -- status -s).",
    )

    p_build = sub.add_parser(
        "build",
        parents=[global_parent],
        help="Run configured build adapter.",
    )
    p_build.add_argument("--profile", default=None, help="Build profile or target name.")
    p_build.add_argument("--clean", action="store_true", default=False, help="Run clean before build.")
    p_build.add_argument("--env", default=None, help="Configured build env_map key.")
    p_build.add_argument("--triage", action="store_true", default=False, help="Collect build log triage.")
    p_build.add_argument("--extra", default=None, help="Extra build arguments string.")

    p_deploy = sub.add_parser(
        "deploy",
        aliases=["upgrade"],
        parents=[global_parent],
        help="Deploy built artifacts or upgrade target DUT.",
    )
    p_deploy.add_argument("--image", default=None, help="Path to image or artifact to deploy.")
    p_deploy.add_argument(
        "--no-reboot",
        dest="no_reboot",
        action="store_true",
        default=False,
        help="Skip target reboot after flashing.",
    )
    p_deploy.add_argument(
        "--allow-same-bank",
        dest="allow_same_bank",
        action="store_true",
        default=None,
        help="Allow deploy to succeed even if active boot bank did not change.",
    )
    p_deploy.add_argument("--timeout", type=float, default=None, help="Reboot recovery timeout (s).")
    p_deploy.add_argument("--port", type=int, default=None, help="HTTP staging port override.")
    p_deploy.add_argument("--extra", default=None, help="Extra deploy arguments string.")
    _add_netns_flags(p_deploy)

    p_verify = sub.add_parser(
        "verify",
        parents=[global_parent],
        help="Execute configured verification suites, probe, or stats.",
    )
    v_suite_grp = p_verify.add_mutually_exclusive_group()
    v_suite_grp.add_argument("--suite", default=None, help="Specific configured verify suite.")
    v_suite_grp.add_argument(
        "--all-suites",
        dest="all_suites",
        action="store_true",
        default=False,
        help="Run all enabled verification suites sequentially.",
    )
    v_mode_grp = p_verify.add_mutually_exclusive_group()
    v_mode_grp.add_argument("--probe", action="store_true", default=False, help="Run DUT probe check.")
    v_mode_grp.add_argument("--stats", action="store_true", default=False, help="Collect DUT stats.")
    v_mode_grp.add_argument("--scenario", default=None, help="Specific scenario or test target.")
    p_verify.add_argument("--extra", default=None, help="Extra verification arguments string.")
    _add_netns_flags(p_verify)

    p_pipeline = sub.add_parser(
        "pipeline",
        parents=[global_parent],
        help="Run status -> build -> deploy -> verify pipeline.",
    )
    p_pipeline.add_argument("--profile", default=None, help="Build profile or target name.")
    p_pipeline.add_argument("--clean", action="store_true", default=False, help="Run clean before build.")
    p_pipeline.add_argument("--env", default=None, help="Configured build env_map key.")
    p_pipeline.add_argument("--triage", action="store_true", default=False, help="Collect build triage.")
    p_pipeline.add_argument(
        "--skip-deploy",
        dest="skip_deploy",
        action="store_true",
        default=False,
        help="Skip deploy step in pipeline.",
    )
    p_pipeline.add_argument("--image", default=None, help="Explicit image path for deploy step.")
    p_pipeline.add_argument(
        "--allow-same-bank",
        dest="allow_same_bank",
        action="store_true",
        default=None,
        help="Allow deploy step to succeed if active boot bank did not change.",
    )
    p_suite_grp = p_pipeline.add_mutually_exclusive_group()
    p_suite_grp.add_argument("--suite", default=None, help="Specific configured verify suite.")
    p_suite_grp.add_argument(
        "--all-suites",
        dest="all_suites",
        action="store_true",
        default=False,
        help="Run all enabled verification suites sequentially.",
    )
    p_pipeline.add_argument("--scenario", default=None, help="Specific verification scenario.")
    p_pipeline.add_argument("--extra", default=None, help="Extra arguments string.")
    _add_netns_flags(p_pipeline)

    p_report = sub.add_parser(
        "report",
        parents=[global_parent],
        help="Generate workflow acceptance reports.",
    )
    report_sub = p_report.add_subparsers(
        dest="report_action",
        required=True,
        parser_class=_DevflowArgumentParser,
    )
    p_report_gen = report_sub.add_parser(
        "generate",
        parents=[global_parent],
        help="Validate stage gates and render Markdown/JSON acceptance reports.",
    )
    p_report_gen.add_argument("--output", default=None, help="Override report output directory.")
    p_report_gen.add_argument(
        "--format",
        choices=("md", "markdown", "json", "both"),
        default="both",
        help="Report output format (default: both).",
    )
    p_report_gen.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Bypass blocked stage gates (requires --reason).",
    )
    p_report_gen.add_argument("--reason", default="", help="Override reason when --force is set.")
    p_report_gen.add_argument("--by", default="", help="Actor recorded on forced gate override.")

    p_metrics = sub.add_parser(
        "metrics",
        parents=[global_parent],
        help="Summarize events.jsonl workflow metrics, retries, timings, and git drift.",
    )
    p_metrics.add_argument(
        "run_id",
        nargs="?",
        default=None,
        help="Run ID to summarize (defaults to --run or active run).",
    )
    p_metrics.add_argument(
        "--all",
        dest="all_runs",
        action="store_true",
        default=False,
        help="Aggregate metrics across all persisted runs and project-level events.",
    )

    sub.add_parser(
        "schema",
        parents=[global_parent],
        help="Emit schema version, stages, exit codes, and command catalog.",
    )

    return parser


def _command_label(args: argparse.Namespace) -> str:
    cmd = str(getattr(args, "command", "devflow"))
    if cmd == "upgrade":
        return "deploy"
    if cmd == "run":
        return f"run {getattr(args, 'run_action', '')}".strip()
    if cmd == "stage":
        return f"stage {getattr(args, 'stage_action', '')}".strip()
    if cmd == "report":
        return f"report {getattr(args, 'report_action', '')}".strip()
    return cmd


def _run_summary(state: Any, *, active_id: str | None = None) -> dict[str, Any]:
    return {
        "work_id": state.work_id,
        "title": state.title,
        "profile": state.profile,
        "active": state.work_id == active_id,
        "updated_at": state.updated_at,
        "stages": {s.value: rec.status.value for s, rec in state.stages.items()},
    }


def _build_error_payload(exc: DevflowError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": exc.error_kind,
        "message": str(exc) or type(exc).__name__,
    }
    if isinstance(exc, CommandError):
        payload["returncode"] = exc.returncode
        if exc.argv:
            payload["argv"] = list(exc.argv)
    return payload


def _exit_code_for_error(exc: DevflowError) -> int:
    code = int(getattr(exc, "exit_code", ExitCode.EXECUTION_ERROR))
    return code if code > 0 else int(ExitCode.EXECUTION_ERROR)


def _load_agents_template() -> str:
    return resources.files("devflow").joinpath("templates", "AGENTS.md").read_text(encoding="utf-8")


def _handle_init(
    args: argparse.Namespace,
    project_root: Path,
    presenter: ConsolePresenter,
) -> tuple[int, dict[str, Any]]:
    target_path = project_root / "devflow.yaml"
    existed = target_path.exists()
    if existed and not args.force:
        raise ConfigError(
            f"Configuration file already exists at '{target_path}'. Pass --force to overwrite."
        )

    payload = _preset_payload(args.preset)
    yaml_body = (
        f"# devflow configuration (preset: {args.preset})\n"
        + yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)
    )

    agents_path = project_root / "AGENTS.md"
    skip_agents = bool(getattr(args, "no_agents", False))
    agents_existed = agents_path.exists()
    agents_created = False
    agents_overwritten = False
    agents_skipped = skip_agents or (agents_existed and not args.force)

    if args.dry_run:
        presenter.step(f"Dry-run init preset '{args.preset}' at '{target_path}'")
        if not agents_skipped:
            presenter.step(f"Dry-run write AGENTS.md template at '{agents_path}'")
    else:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(yaml_body, encoding="utf-8")
        presenter.info(f"Wrote '{target_path}' using preset '{args.preset}'")

        if not agents_skipped:
            agents_path.write_text(_load_agents_template(), encoding="utf-8")
            agents_created = not agents_existed
            agents_overwritten = agents_existed
            presenter.info(f"Wrote '{agents_path}'")
        elif agents_existed and not skip_agents:
            presenter.warn(
                f"Preserved existing '{agents_path}'. Pass --force to overwrite it."
            )

    return (
        int(ExitCode.SUCCESS),
        {
            "preset": args.preset,
            "config_path": str(target_path),
            "overwritten": existed,
            "agents_md_path": None if skip_agents else str(agents_path),
            "agents_md_created": agents_created,
            "agents_md_overwritten": agents_overwritten,
            "agents_md_skipped": agents_skipped,
            "dry_run": bool(args.dry_run),
        },
    )


def _handle_run(
    args: argparse.Namespace,
    workflow: WorkflowService,
    store: FileStateStore,
) -> dict[str, Any]:
    action = args.run_action
    if action == "create":
        state = workflow.create_run(args.title, run_id=args.run_id)
        return {
            "run_id": state.work_id,
            "run_dir": str(store.run_dir(state.work_id)),
            "state": state.to_dict(),
        }
    if action == "list":
        runs = workflow.list_runs()
        active_id = store.get_active_run_id()
        return {
            "active_run_id": active_id,
            "count": len(runs),
            "runs": [_run_summary(item, active_id=active_id) for item in runs],
        }
    if action == "use":
        state = workflow.use_run(args.run_id)
        return {
            "run_id": state.work_id,
            "state": state.to_dict(),
        }
    if action == "show":
        target_id = args.run_id if args.run_id is not None else args.run
        state = workflow.get_run(target_id)
        payload: dict[str, Any] = {
            "run_id": state.work_id,
            "stages": {s.value: rec.status.value for s, rec in state.stages.items()},
            "state": state.to_dict(),
        }
        events_file = store.events_path(state.work_id)
        if events_file.is_file():
            ev_list = read_events(events_file)
            git_fp = _probe_cfg_git(workflow._config)
            m = compute_metrics(ev_list, run_id=state.work_id, state=state, current_git=git_fp)
            payload["drift"] = m["drift"]
        return payload
    raise _CliUsageError(f"Unknown run subcommand: {action}")


def _resolve_source_repo_dir(cfg: Any) -> Path:
    raw = cfg.source.options.get("repo_path")
    if isinstance(raw, str) and raw.strip():
        cand = Path(raw)
        return cand if cand.is_absolute() else (cfg.project_root / cand).resolve()
    return cfg.project_root


def _probe_cfg_git(cfg: Any) -> Any:
    return probe_git_fingerprint(
        _resolve_source_repo_dir(cfg),
        ignore_dir=cfg.workflow.state_dir,
    )


def _resolve_actor(args: argparse.Namespace) -> str:
    raw = getattr(args, "actor", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    env_actor = os.environ.get("DEVFLOW_ACTOR", "").strip()
    return env_actor or "unknown"


def _handle_metrics(
    args: argparse.Namespace,
    cfg: Any,
    store: FileStateStore,
) -> dict[str, Any]:
    git_fp = _probe_cfg_git(cfg)
    if bool(getattr(args, "all_runs", False)):
        all_events: list[dict[str, Any]] = []
        all_events.extend(read_events(store.events_path(None)))
        runs = store.list_runs()
        for item in runs:
            all_events.extend(read_events(store.events_path(item.work_id)))
        all_events.sort(key=lambda e: str(e.get("ts") or ""))
        metrics = compute_metrics(all_events, current_git=git_fp)
        metrics["scope"] = "all"
        metrics["run_count"] = len(runs)
        metrics["runs"] = [item.work_id for item in runs]
        return metrics

    target_id = args.run_id if args.run_id is not None else args.run
    if target_id is None:
        target_id = store.get_active_run_id()
    if target_id is None:
        events = read_events(store.events_path(None))
        metrics = compute_metrics(events, current_git=git_fp)
        metrics["scope"] = "project"
        return metrics

    state = store.load_state(target_id)
    events = read_events(store.events_path(state.work_id))
    metrics = compute_metrics(events, run_id=state.work_id, state=state, current_git=git_fp)
    metrics["scope"] = "run"
    return metrics


def _record_audit_event(
    *,
    store: FileStateStore | None,
    cfg: Any | None,
    cmd_label: str,
    args: argparse.Namespace,
    run_id: str | None,
    exit_code: int,
    duration_ms: float,
    data: Mapping[str, Any],
    error_payload: Mapping[str, Any] | None,
) -> None:
    if store is None or cfg is None:
        return
    if cmd_label in {"schema", "metrics", "init"}:
        return
    if bool(getattr(args, "dry_run", False)):
        return
    if not store.root_dir.is_dir():
        return

    resolved_run_id = run_id
    if not resolved_run_id:
        cand = data.get("run_id") if isinstance(data, Mapping) else None
        if isinstance(cand, str) and cand.strip():
            resolved_run_id = cand.strip()
    if not resolved_run_id:
        resolved_run_id = getattr(args, "run", None) or store.get_active_run_id()

    git_fp = _probe_cfg_git(cfg)
    summary = ""
    if error_payload and error_payload.get("message"):
        summary = str(error_payload["message"])[:200]
    elif isinstance(data, Mapping):
        if isinstance(data.get("summary"), str):
            summary = data["summary"][:200]
        elif isinstance(data.get("result"), Mapping) and isinstance(data["result"].get("summary"), str):
            summary = data["result"]["summary"][:200]
        elif isinstance(data.get("results"), list) and data["results"]:
            summaries = [
                str(r.get("summary") or "")
                for r in data["results"]
                if isinstance(r, Mapping) and r.get("summary")
            ]
            summary = "; ".join(summaries)[:200]

    stage_name = ""
    status_after = ""
    stale_count = 0
    if isinstance(data, Mapping):
        if isinstance(data.get("stage"), str):
            stage_name = data["stage"]
        if isinstance(data.get("status"), str):
            status_after = data["status"]
        if isinstance(data.get("stale_stages"), list):
            stale_count = len(data["stale_stages"])

    event: dict[str, Any] = {
        "command": cmd_label,
        "run_id": resolved_run_id or "",
        "actor": _resolve_actor(args),
        "exit_code": int(exit_code),
        "ok": int(exit_code) == int(ExitCode.SUCCESS),
        "duration_ms": round(duration_ms, 1),
        "dry_run": False,
        "forced": bool(getattr(args, "force", False)),
        "error_kind": str(error_payload.get("kind") or "") if error_payload else "",
        "summary": summary,
        "stage": stage_name,
        "status_after": status_after,
        "stale_count": stale_count,
        "git_head": git_fp.head,
        "git_dirty": git_fp.dirty,
    }

    target_path = (
        store.events_path(resolved_run_id)
        if resolved_run_id and store.run_dir(resolved_run_id).is_dir()
        else store.events_path(None)
    )
    try:
        append_event(target_path, event)
    except OSError:
        pass


def _handle_stage(
    args: argparse.Namespace,
    workflow: WorkflowService,
) -> dict[str, Any]:
    action = args.stage_action
    stage_enum = Stage(args.stage)
    if action == "start":
        state = workflow.start_stage(stage_enum, run_id=args.run, note=args.note)
    elif action == "submit":
        state = workflow.submit_stage(
            stage_enum,
            run_id=args.run,
            artifact_path=args.artifact,
            note=args.note,
            force=args.force,
            reason=args.reason,
        )
    elif action == "approve":
        state = workflow.approve_stage(
            stage_enum,
            run_id=args.run,
            reviewer=args.by,
            note=args.note,
        )
    elif action == "reject":
        state = workflow.reject_stage(
            stage_enum,
            reason=args.reason,
            run_id=args.run,
        )
    else:
        raise _CliUsageError(f"Unknown stage subcommand: {action}")

    payload: dict[str, Any] = {
        "run_id": state.work_id,
        "stage": stage_enum.value,
        "status": state.stages[stage_enum].status.value,
        "state": state.to_dict(),
    }
    if action == "reject":
        payload["stale_stages"] = [
            s.value for s, rec in state.stages.items() if rec.status == StageStatus.STALE
        ]
    return payload


def _handle_execution(
    args: argparse.Namespace,
    cmd_label: str,
    execution: ExecutionService,
    active_runner: CommandRunner,
) -> tuple[int, dict[str, Any], Mapping[str, Any] | None]:
    dry_run = bool(args.dry_run)
    error_payload: Mapping[str, Any] | None = None

    if cmd_label == "status":
        outcome = execution.status(
            run_id=args.run,
            netns=args.netns,
            host_net=args.host_net,
            dry_run=dry_run,
        )
        exit_code = int(ExitCode.SUCCESS)
        data = outcome.to_dict()
    elif cmd_label == "git":
        raw_git_args = list(getattr(args, "git_args", []) or [])
        if raw_git_args and raw_git_args[0] == "--":
            raw_git_args = raw_git_args[1:]
        if not raw_git_args:
            raise _CliUsageError(
                "Missing git command arguments. Example: devflow git -- status -s"
            )
        git_target = "remote" if args.git_remote else ("local" if args.git_local else "auto")
        g_out = execution.git(
            raw_git_args,
            repo=args.repo,
            target=git_target,
            allow_destructive=bool(args.allow_destructive),
            dry_run=dry_run,
        )
        ok = g_out.succeeded
        exit_code = int(ExitCode.SUCCESS) if ok else int(ExitCode.EXECUTION_ERROR)
        if not ok:
            msg = (
                g_out.result.stderr.strip()
                or f"git command exited with code {g_out.result.returncode}"
            )
            error_payload = {
                "kind": "execution",
                "message": msg,
                "returncode": g_out.result.returncode,
            }
        data = g_out.to_dict()
    elif cmd_label == "build":
        b_out = execution.build(
            run_id=args.run,
            profile=args.profile,
            clean=args.clean,
            env_name=args.env,
            triage=args.triage,
            extra_args=args.extra,
            dry_run=dry_run,
        )
        ok = b_out.succeeded
        exit_code = int(ExitCode.SUCCESS) if ok else int(ExitCode.EXECUTION_ERROR)
        if not ok:
            error_payload = {
                "kind": "execution",
                "message": b_out.result.summary or "Build failed.",
            }
        data = b_out.to_dict()
    elif cmd_label == "deploy":
        d_out = execution.deploy(
            run_id=args.run,
            image=args.image,
            netns=args.netns,
            host_net=args.host_net,
            http_port=args.port,
            reboot=not args.no_reboot,
            reboot_timeout_s=args.timeout,
            allow_same_bank=args.allow_same_bank,
            extra_args=args.extra,
            dry_run=dry_run,
        )
        ok = d_out.succeeded
        exit_code = int(ExitCode.SUCCESS) if ok else int(ExitCode.EXECUTION_ERROR)
        if not ok:
            error_payload = {
                "kind": "execution",
                "message": d_out.result.summary or "Deploy failed.",
            }
        data = d_out.to_dict()
    elif cmd_label == "verify":
        mode = "probe" if args.probe else ("stats" if args.stats else "scenario")
        v_out = execution.verify(
            run_id=args.run,
            suite=args.suite,
            all_suites=args.all_suites,
            mode=mode,
            scenario=args.scenario,
            netns=args.netns,
            host_net=args.host_net,
            extra_args=args.extra,
            dry_run=dry_run,
        )
        ok = v_out.passed
        exit_code = int(ExitCode.SUCCESS) if ok else int(ExitCode.EXECUTION_ERROR)
        if not ok:
            failures = [f for item in v_out.results for f in item.failures]
            msg = "; ".join(failures) if failures else "Verification suite failed."
            error_payload = {"kind": "execution", "message": msg}
        data = v_out.to_dict()
    elif cmd_label == "pipeline":
        p_out = execution.pipeline(
            run_id=args.run,
            profile=args.profile,
            clean=args.clean,
            env_name=args.env,
            triage=args.triage,
            skip_deploy=args.skip_deploy,
            image=args.image,
            allow_same_bank=args.allow_same_bank,
            suite=args.suite,
            all_suites=args.all_suites,
            scenario=args.scenario,
            netns=args.netns,
            host_net=args.host_net,
            extra_args=args.extra,
            dry_run=dry_run,
        )
        ok = p_out.succeeded
        exit_code = int(ExitCode.SUCCESS) if ok else int(ExitCode.EXECUTION_ERROR)
        if not ok:
            msg = (
                f"Pipeline aborted at '{p_out.aborted_at}'."
                if p_out.aborted_at
                else "Pipeline failed."
            )
            error_payload = {"kind": "execution", "message": msg}
        data = p_out.to_dict()
    else:  # pragma: no cover - exhaustive guard
        raise _CliUsageError(f"Unsupported execution command: {cmd_label}")

    if dry_run and isinstance(active_runner, DryRunRunner):
        data["dry_run_commands"] = list(active_runner.formatted_commands)

    return (exit_code, data, error_payload)


def _dispatch(
    args: argparse.Namespace,
    presenter: ConsolePresenter,
    *,
    runner: CommandRunner | None,
    registry: AdapterRegistry | None,
) -> int:
    cmd_label = _command_label(args)
    started_at = time.perf_counter()
    if args.project_root is not None:
        project_root = Path(args.project_root).resolve()
    elif args.config is not None and cmd_label != "init":
        project_root = Path(args.config).resolve().parent
    else:
        project_root = Path.cwd()

    cfg: Any | None = None
    store: FileStateStore | None = None

    try:
        if cmd_label == "schema":
            schema_doc = _build_schema_catalog()
            presenter.render_result(cmd_label, True, int(ExitCode.SUCCESS), schema_doc)
            return int(ExitCode.SUCCESS)

        if cmd_label == "init":
            exit_code, data = _handle_init(args, project_root, presenter)
            presenter.render_result(cmd_label, True, exit_code, data)
            return exit_code

        config_path = Path(args.config) if args.config is not None else None
        cfg = load_devflow_config(project_root, config_path=config_path)
        state_root = cfg.project_root / cfg.workflow.state_dir
        store = FileStateStore(state_root)
        active_registry = registry if registry is not None else create_default_registry()

        if cmd_label == "metrics":
            data = _handle_metrics(args, cfg, store)
            presenter.render_result(cmd_label, True, int(ExitCode.SUCCESS), data)
            return int(ExitCode.SUCCESS)

        if cmd_label.startswith("run "):
            workflow = WorkflowService(cfg, store, presenter=presenter)
            data = _handle_run(args, workflow, store)
            _record_audit_event(
                store=store,
                cfg=cfg,
                cmd_label=cmd_label,
                args=args,
                run_id=str(data.get("run_id") or "") or None,
                exit_code=int(ExitCode.SUCCESS),
                duration_ms=(time.perf_counter() - started_at) * 1000.0,
                data=data,
                error_payload=None,
            )
            presenter.render_result(cmd_label, True, int(ExitCode.SUCCESS), data)
            return int(ExitCode.SUCCESS)

        if cmd_label.startswith("stage "):
            workflow = WorkflowService(cfg, store, presenter=presenter)
            data = _handle_stage(args, workflow)
            _record_audit_event(
                store=store,
                cfg=cfg,
                cmd_label=cmd_label,
                args=args,
                run_id=str(data.get("run_id") or "") or None,
                exit_code=int(ExitCode.SUCCESS),
                duration_ms=(time.perf_counter() - started_at) * 1000.0,
                data=data,
                error_payload=None,
            )
            presenter.render_result(cmd_label, True, int(ExitCode.SUCCESS), data)
            return int(ExitCode.SUCCESS)

        if cmd_label == "report generate":
            report_svc = ReportService(cfg, store, active_registry, presenter=presenter)
            target_run_id = args.run or store.get_active_run_id()
            report_metrics: dict[str, Any] | None = None
            if target_run_id and store.run_dir(target_run_id).is_dir():
                try:
                    pre_state = store.load_state(target_run_id)
                    ev_list = read_events(store.events_path(target_run_id))
                    git_fp = _probe_cfg_git(cfg)
                    report_metrics = compute_metrics(
                        ev_list,
                        run_id=target_run_id,
                        state=pre_state,
                        current_git=git_fp,
                    )
                except DevflowError:
                    report_metrics = None
            report = report_svc.generate(
                run_id=args.run,
                output_dir=args.output,
                fmt=args.format,
                force=args.force,
                reason=args.reason,
                actor=args.by or _resolve_actor(args),
                metrics=report_metrics,
            )
            data = {"schema_version": _SCHEMA_VERSION, **report.to_dict()}
            _record_audit_event(
                store=store,
                cfg=cfg,
                cmd_label=cmd_label,
                args=args,
                run_id=report.work_id,
                exit_code=int(ExitCode.SUCCESS),
                duration_ms=(time.perf_counter() - started_at) * 1000.0,
                data=data,
                error_payload=None,
            )
            presenter.render_result(cmd_label, True, int(ExitCode.SUCCESS), data)
            return int(ExitCode.SUCCESS)

        base_runner: CommandRunner = runner if runner is not None else LocalRunner()
        if args.dry_run and not isinstance(base_runner, DryRunRunner):
            active_runner: CommandRunner = DryRunRunner(
                inner=base_runner,
                on_command=(
                    (lambda cmd: presenter.step(f"dry-run: {cmd}"))
                    if args.verbose
                    else None
                ),
            )
        else:
            active_runner = base_runner

        execution = ExecutionService(
            cfg,
            store,
            active_registry,
            runner=active_runner,
            presenter=presenter,
        )
        exit_code, data, err_payload = _handle_execution(
            args, cmd_label, execution, active_runner
        )
        _record_audit_event(
            store=store,
            cfg=cfg,
            cmd_label=cmd_label,
            args=args,
            run_id=str(data.get("run_id") or "") or None,
            exit_code=exit_code,
            duration_ms=(time.perf_counter() - started_at) * 1000.0,
            data=data,
            error_payload=err_payload,
        )
        presenter.render_result(
            cmd_label,
            exit_code == int(ExitCode.SUCCESS),
            exit_code,
            data,
            error=err_payload,
        )
        return exit_code

    except DevflowError as exc:
        exit_code = _exit_code_for_error(exc)
        err_payload = _build_error_payload(exc)
        _record_audit_event(
            store=store,
            cfg=cfg,
            cmd_label=cmd_label,
            args=args,
            run_id=getattr(args, "run", None),
            exit_code=exit_code,
            duration_ms=(time.perf_counter() - started_at) * 1000.0,
            data={},
            error_payload=err_payload,
        )
        presenter.render_result(
            cmd_label,
            False,
            exit_code,
            {},
            error=err_payload,
        )
        return exit_code
    except Exception as exc:
        exit_code = int(ExitCode.EXECUTION_ERROR)
        err_payload = {
            "kind": "runtime",
            "message": str(exc) or type(exc).__name__,
        }
        _record_audit_event(
            store=store,
            cfg=cfg,
            cmd_label=cmd_label,
            args=args,
            run_id=getattr(args, "run", None),
            exit_code=exit_code,
            duration_ms=(time.perf_counter() - started_at) * 1000.0,
            data={},
            error_payload=err_payload,
        )
        presenter.render_result(
            cmd_label,
            False,
            exit_code,
            {},
            error=err_payload,
        )
        return exit_code


def _normalize_extra_flag(raw_argv: Sequence[str]) -> list[str]:
    """Attach the value token after ``--extra`` via ``=`` so leading dashes parse cleanly."""
    normalized: list[str] = []
    idx = 0
    total = len(raw_argv)
    while idx < total:
        token = raw_argv[idx]
        if token == "--":
            normalized.extend(raw_argv[idx:])
            break
        if token == "--extra" and idx + 1 < total:
            normalized.append(f"--extra={raw_argv[idx + 1]}")
            idx += 2
            continue
        normalized.append(token)
        idx += 1
    return normalized


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    registry: AdapterRegistry | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Parse CLI arguments, compose services, and return a semantic exit code."""
    raw_argv = _normalize_extra_flag(list(argv) if argv is not None else sys.argv[1:])
    parser = _build_parser()

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        if exc.code is None:
            return int(ExitCode.SUCCESS)
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR)
    except _CliUsageError as exc:
        as_json = "--json" in raw_argv
        no_color = "--no-color" in raw_argv
        verbose = ("-v" in raw_argv) or ("--verbose" in raw_argv)
        err_presenter = create_presenter(
            as_json=as_json,
            no_color=no_color,
            verbose=verbose,
            stdout=stdout,
            stderr=stderr,
        )
        if not as_json:
            target_err = stderr if stderr is not None else sys.stderr
            target_err.write(parser.format_usage())
            target_err.flush()
        err_presenter.render_result(
            "devflow",
            False,
            int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR),
            {},
            error={"kind": "cli", "message": str(exc)},
        )
        return int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR)

    try:
        log_ctx = tee_output_to_file(Path(args.log_file)) if args.log_file else nullcontext()
        with log_ctx:
            presenter = create_presenter(
                as_json=bool(args.as_json),
                no_color=bool(args.no_color),
                verbose=bool(args.verbose),
                stdout=stdout,
                stderr=stderr,
            )
            return _dispatch(args, presenter, runner=runner, registry=registry)
    except KeyboardInterrupt:
        fallback = create_presenter(
            as_json=bool(args.as_json),
            no_color=bool(args.no_color),
            verbose=bool(args.verbose),
            stdout=stdout,
            stderr=stderr,
        )
        fallback.render_result(
            _command_label(args),
            False,
            130,
            {},
            error={"kind": "interrupted", "message": "Interrupted by user (Ctrl+C)."},
        )
        return 130
    except OSError as exc:
        fallback = create_presenter(
            as_json=bool(args.as_json),
            no_color=bool(args.no_color),
            verbose=bool(args.verbose),
            stdout=stdout,
            stderr=stderr,
        )
        exit_code = int(ExitCode.CONFIG_OR_PRIVILEGE_ERROR)
        fallback.render_result(
            _command_label(args),
            False,
            exit_code,
            {},
            error={"kind": "config", "message": f"Failed to open log file: {exc}"},
        )
        return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
