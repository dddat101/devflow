# Architecture

`devflow` is structured as a Hexagonal (Ports-and-Adapters) Python package with strict one-way dependencies.

## Layered Dependency Graph

Inner layers never import outer layers:

```text
cli / presentation (argparse entrypoint, TerminalPresenter, JsonPresenter)
        |
        v
application (WorkflowService, ExecutionService, ReportService)
        |
        +-----------------------+
        v                       v
    ports (Protocols)     adapters (git, command, remote_ssh, noop, pytest, netlab, report)
        |                       |
        +-----------+-----------+
                    v
         domain (frozen dataclasses, StagePolicy, typed exceptions)
                    ^
                    |
         config (5-layer loader) & infra (CommandRunner, FileStateStore, logging_utils)
```

### Layer Responsibilities

- **domain (`src/devflow/domain/`)**:
  - `models.py`: Immutable frozen dataclasses (`WorkItemState`, `StageRecord`, `EvidenceRef`, `ApprovalRecord`, `GateOverrideRecord`, `SourceStatus`, `GitCommandResult`, `TriageFinding`, `BuildResult`, `DeployResult`, `VerifyResult`, `AcceptanceReport`) with deterministic `schema_version: 1` serialization.
  - `stages.py`: `Stage` (`analyze`, `plan`, `develop`, `test`, `report`), `StageStatus` (`pending`, `in_progress`, `awaiting_approval`, `approved`, `passed`, `failed`, `stale`, `skipped`), and pure `StagePolicy` transitions.
  - `exceptions.py`: `DevflowError` hierarchy mapped to `ExitCode` (`0..4`).
- **ports (`src/devflow/ports/`)**:
  - `CommandRunner`, `StateStore`, `ConsolePresenter`, `SourceAdapter`, `BuildAdapter`, `DeployAdapter`, `VerifyAdapter`, `ReportRenderer`.
- **config & infra (`src/devflow/config/`, `src/devflow/infra/`)**:
  - 5-layer `load_devflow_config` with strict key validation.
  - `LocalRunner`, `SshRunner`, `SudoRunner` (non-interactive `sudo -n` elevation), `DryRunRunner`, `FakeCommandRunner`.
  - `FileStateStore` using atomic temp-file + `fsync` + `os.replace` writes.
  - `strip_ansi` and `tee_output_to_file` for clean `--log-file` transcripts.
- **adapters (`src/devflow/adapters/`)**:
  - `AdapterRegistry` with built-ins and entry-point plugin discovery.
  - Built-in implementations for source, build, deploy, verify, and report rendering.
- **application (`src/devflow/application/`)**:
  - `WorkflowService`: work-item run management and formal stage transitions.
  - `ExecutionService`: independent `status`, `git`, `build`, `deploy`, `verify`, and `pipeline` orchestration with automatic evidence recording.
  - `ReportService`: gate validation, evidence aggregation, and Markdown/JSON report rendering.
- **presentation & cli (`src/devflow/presentation/`, `src/devflow/cli/`)**:
  - `TerminalPresenter` (stdlib-only, conditional ANSI color on TTY) and `JsonPresenter` (single-object JSON on `stdout`).
  - Thin `argparse` entrypoint in `devflow.cli.main` (no direct `subprocess` or `print()` calls).

## Five-Stage State Machine & Persistence

Work items are stored under `<project_root>/<workflow.state_dir>/` (default `.devflow/`):

```text
.devflow/
+-- active_run
\-- runs/
    \-- <run_id>/
        +-- state.json
        +-- 01_requirements.md
        +-- 02_plan.md
        +-- evidence/
        |   +-- status_<ts>.json
        |   +-- build_<ts>.json
        |   +-- triage_<ts>.json
        |   +-- deploy_<ts>.json
        |   +-- verify_<suite>_<ts>.json
        |   \-- <suite>_<ts>/
        +-- 05_acceptance_report.md
        \-- 05_acceptance_report.json
```

### Independent Execution vs. Formal Gates

- **Execution commands never block:** `status`, `git`, `build`, `deploy` (`upgrade`), `verify`, and `pipeline` execute freely whether or not an active run exists or upstream stages are approved.
- **Automatic evidence capture:** When an active run exists (or `--run <id>` is specified) and `--dry-run` is not set, execution commands persist JSON evidence under `evidence/` and update `develop` (for `build`) or `test` (for `deploy`/`verify`). Diagnostic modes `verify --probe` and `verify --stats` record evidence without altering `test` pass/fail status.
- **Formal checkpoints:**
  - `stage submit <stage>` verifies stage artifacts (`01_requirements.md` / `02_plan.md` non-empty, or passing build/verify evidence) and transitions to `awaiting_approval` if `<stage>` is in `workflow.require_approval`, or `passed` otherwise.
  - `stage approve <stage>` records an `ApprovalRecord` and sets status to `approved`.
  - `report generate` checks that `analyze`, `plan`, `develop`, and `test` are satisfied (`approved`, `passed`, or `skipped`). Otherwise it raises `GateBlockedError` (exit code `3`) unless `--force --reason "<why>"` is supplied, which records a `GateOverrideRecord` in `state.json` and renders a warning banner in the report.

### `STALE` Downstream Invalidation

Downstream stages in `awaiting_approval`, `approved`, or `passed` are automatically transitioned to `stale` in two cases:

1. `stage reject <stage> --reason "<why>"` moves `<stage>` back to `in_progress` and marks all strictly downstream stages `stale`.
2. Executing a new `build` (invalidating `test` and `report`) or an enabled `deploy` (invalidating `test` if previously satisfied, plus `report`) marks downstream stages `stale` so stale verification evidence can never produce a silent passing acceptance report.

## Cross-Repo Contract with `netlab`

`devflow` never imports `netlab` Python modules. All coordination uses subprocess CLI invocations and `schema_version: 1` JSON documents:

1. **DUT probe (`status` / `verify --probe`):**
   - Invokes `netlab --profile <p> [--work-dir <d>] dut probe [--netns <ns> | --host-net] [--dry-run] --json`.
   - Parses `{"schema_version": 1, "ok": bool, "probe": {...}, "boot_state": {...}}`.
2. **DUT telemetry (`verify --stats`):**
   - Invokes `netlab --profile <p> [--work-dir <d>] dut status [--netns <ns> | --host-net] [--dry-run] --json`.
   - Parses `{"schema_version": 1, "ok": bool, "telemetry": {...}, "boot_state": {...}}`.
3. **DUT firmware upgrade (`deploy` / `upgrade`):**
   - Invokes `netlab --profile <p> [--work-dir <d>] dut upgrade <image> [--netns <ns> | --host-net] [--port <p>] [--no-reboot] [--allow-same-bank] [--timeout <s>] [--dry-run] --json`.
   - Parses `{"schema_version": 1, "ok": bool, "upgrade": {"image_name", "image_bytes", "pre_boot", "post_boot", "bank_switched", "rebooted", "reboot_recovery_s"}}`.
4. **Scenario verification (`verify` / `verify --scenario`):**
   - Invokes `pytest <target> --profile <p> [--work-dir <d>] --artifact-dir <evidence_dir> [--dry-run] ...`.
   - Discovers `Scorecard` JSON files (`schema_version: 1`, `test_id`, `verdict`) and `captures/manifest.json` (`schema_version: 1`) inside `<evidence_dir>`.
5. **Structured error mapping:**
   - Any `netlab dut ... --json` failure payload `{"schema_version": 1, "ok": false, "error": {"kind": "...", "message": "..."}}` maps `"connectivity"` -> `ConnectivityError` (exit `4`), `"privilege"` -> `PrivilegeError` (exit `2`), `"config"` -> `ConfigError` (exit `2`), and `"execution"` -> `ExecutionError` (exit `1`).

### Selective Privilege Boundary

`devflow` runs as the regular non-root user so local git state, SSH keys, and `.devflow/` ownership remain intact. When `netlab` or `pytest` options enable `use_sudo: "auto"` and a network namespace (`--netns`) or `netlab` scenario requires root while `os.geteuid() != 0`, `SudoRunner` prepends `sudo -n` while preserving the explicit `netlab_bin` / `pytest_bin` path. If non-interactive sudo fails, `devflow` raises `PrivilegeError` (exit code `2`) with actionable `NOPASSWD` guidance.

## Plugin Entry Points

Third-party packages can extend `devflow` via Python `importlib.metadata` entry points in five groups:

- `devflow.source`
- `devflow.build`
- `devflow.deploy`
- `devflow.verify`
- `devflow.report`

Each registered adapter class or factory receives `options` (validated strictly by the adapter itself via `validate_options()`) and optional injected dependencies (`runner`, `project_root`).
