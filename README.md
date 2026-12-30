# devflow

Standalone, deterministic, vendor-neutral 5-stage development workflow toolkit for human engineers and AI coding agents.

`devflow` orchestrates source inspection, local or remote builds with structured log triage, target deployments, multi-suite verification, and traceable acceptance reporting behind a clean CLI with optional `--json` (`schema_version: 1`) output.

## Key Features

- **5-stage SDLC tracking:** Manages `analyze -> plan -> develop -> test -> report` with per-work-item run directories, stage documents, evidence JSONs, and Markdown/JSON acceptance reports.
- **Independent, non-blocking execution:** Run `status`, `git`, `build`, `deploy`, `verify`, or `pipeline` at any time without blocking on upstream approvals; active runs capture evidence automatically.
- **Formal checkpoints & `STALE` invalidation:** Enforce human approvals on configured stages (`require_approval: ["analyze", "plan"]`), reject back to `in_progress`, and automatically mark downstream stages `stale` when requirements change or a newer build/deploy lands.
- **Audit event log & drift metrics:** Append-only `events.jsonl` captures every non-dry-run CLI invocation (with `--actor` / `DEVFLOW_ACTOR`, `duration_ms`, `exit_code`, and `git` HEAD/dirty fingerprint), surfaced in `devflow metrics` and `05_acceptance_report.md` / `.json`.
- **Composable multi-repo workflows:** Combine local or remote SSH builds, `netlab` DUT upgrades and network-lab scenarios, and external `pytest` API test suites under one project config.
- **Human-first & AI-ready:** Stdlib-only conditional-ANSI terminal output for humans; single-object JSON output, semantic exit codes (`0..4`), and `devflow schema --json` for AI agents.
- **Minimal dependencies:** Python `>= 3.10` and `pyyaml>=6.0` only.

## Quickstart

Create a virtual environment and install in editable mode:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Initialize a project, create a work-item run, and execute a dry-run preview:

```bash
devflow init --preset python
devflow run create "Add health check endpoint" --id WI-101
devflow status
devflow pipeline --dry-run
```

Run the real build and verification pipeline, approve required stages, and generate the acceptance report:

```bash
devflow stage submit analyze --note "Requirements ready"
devflow stage approve analyze --by lead
devflow stage submit plan --note "Plan ready"
devflow stage approve plan --by lead

devflow pipeline
devflow report generate
devflow metrics
```

## Five-Stage Lifecycle

Each work item is persisted under `.devflow/runs/<run_id>/`:

1. **analyze** (`01_requirements.md`): Problem statement, scope, and acceptance criteria.
2. **plan** (`02_plan.md`): Implementation plan, interfaces, and test strategy.
3. **develop** (`evidence/build_*.json`, `evidence/triage_*.json`): Build execution and compiler/log triage.
4. **test** (`evidence/deploy_*.json`, `evidence/verify_*.json`): Deployment/upgrade and verification suites.
5. **report** (`05_acceptance_report.md`, `05_acceptance_report.json`): Aggregated acceptance report with gate-override audit trail.

## Project Presets

`devflow init --preset <name>` supports four built-in presets:

| Preset | Build Adapter | Deploy Adapter | Verify Adapter(s) | Typical Use Case |
| :--- | :--- | :--- | :--- | :--- |
| `generic` | `command` | `noop` (disabled) | `command` | General Makefile / shell projects |
| `python` | `command` | `noop` (disabled) | `pytest` | Python libraries and services |
| `firmware-netlab` | `remote_ssh` | `netlab_dut` | `netlab` | Firmware build + DUT upgrade + `netlab` verification |
| `firmware-suite` | `remote_ssh` | `netlab_dut` | `suites: {netlab, api}` | 3-repo firmware + `netlab` + external `pytest` API suite |

## 3-Repo Firmware + `netlab` + API Workflow Example

When using `--preset firmware-suite`, `devflow` coordinates three sibling repositories without coupling their internals:

```text
workspace/
+-- firmware-repo/     # source (git) + remote_ssh build targets
+-- netlab/            # DUT upgrade (`netlab dut upgrade`) & scenario tests (`netlab`)
\-- api-validator/     # External REST/RPC pytest repository (`api` suite)
```

Initialize and preview all stages offline:

```bash
devflow init --preset firmware-suite
devflow run create "Release candidate validation" --id FW-2026-01

# Preview full pipeline (status -> build -> deploy -> default verify suite)
devflow pipeline --dry-run --json

# Run git commands on the configured source repo (uses remote SSH when prefer_remote=true)
devflow git --json -- status -s
devflow git --json -- log -n 5 --oneline

# Probe target DUT via netlab
devflow verify --suite netlab --probe --dry-run --json

# Run external API pytest suite targeting a specific directory
devflow verify --suite api --scenario tests/api/service/ --dry-run --json

# Run all enabled verification suites sequentially
devflow verify --all-suites --dry-run --json
```

Store machine-specific SSH hosts, users, keys, and local paths in gitignored `devflow.local.yaml` so `devflow.yaml` stays clean and portable.

## Documentation

- [Comprehensive Overview (English)](docs/overview.md) | [Vietnamese](docs/overview.vi.md) - End-to-end narrative covering SDLC fundamentals, developer pain points in the AI era, how `devflow` solves them, combining `devflow` with `superpowers`, walkthroughs, and metrics.
- [Setup & Usage Guide](docs/setup-and-usage.md) - Step-by-step installation, `sudo`/`SSH` setup, 3-repo firmware + `netlab` + API configuration, manual workflows, and troubleshooting.
- [Architecture](docs/architecture.md) - Hexagonal layers, 5-stage state machine, `STALE` invalidation, `netlab` JSON contract, and entry-point plugins.
- [Configuration](docs/configuration.md) - 5-layer precedence, `devflow.local.yaml`, `DEVFLOW_*` environment overrides, and built-in adapter options.
- [AI Agent Usage](docs/ai-agent-usage.md) - `--json` contract (`schema_version: 1`), semantic exit codes, `devflow schema --json`, and human approval gates.
- [Companion Agent Skill](skills/devflow/SKILL.md) - Ready-to-load `SKILL.md` for AI coding agents driving `devflow`.
