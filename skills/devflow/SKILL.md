---
name: devflow
description: Drive the standalone devflow 5-stage development workflow CLI for source inspection, builds, log triage, deployments, multi-suite verification, and acceptance reporting.
---

# devflow AI Agent Skill

Use `devflow` as a deterministic, composable CLI toolkit across the five SDLC stages (`analyze`, `plan`, `develop`, `test`, `report`).

## Core Rules

1. **Discover capabilities first:** Run `devflow schema --json` once in a workspace to inspect `schema_version`, `stages`, `stage_statuses`, `presets`, `exit_codes`, `global_flags`, and `commands`.
2. **Always use `--json` (and set `DEVFLOW_ACTOR=agent`):** Pass `--json` on every `devflow` invocation when parsing results programmatically. `--json` writes exactly one valid JSON document (`schema_version: 1`) to `stdout` with zero ANSI escape sequences. Optional `--verbose` diagnostics go to `stderr`. Set `DEVFLOW_ACTOR=agent` (or pass `--actor agent`) so `events.jsonl` distinguishes agent vs human invocations.
3. **Preview before mutating:** Use `--dry-run` (`-n`) with `--json` to inspect `data.dry_run_commands` before executing builds, firmware upgrades, or multi-suite runs when environment state is uncertain.
4. **Invoke execution tools independently:** Commands `status`, `git`, `build`, `deploy` (`upgrade`), `verify`, and `pipeline` never block on upstream `analyze` or `plan` approvals. When a work-item run is active (or `--run <id>` is set), `status`, `build`, `deploy`, and `verify` automatically record evidence into `.devflow/runs/<run_id>/evidence/` and update `develop` or `test`.
5. **Pause for human approval on exit code `3`:** Never pass `--force` to `stage submit` or `report generate` unless a human operator explicitly directs you to override the gate and provides the audit `--reason`.

## Discovery & Setup

```bash
devflow schema --json
devflow init --preset <generic|python|firmware-netlab|firmware-suite> [--no-agents] --json
devflow run create "<title>" [--id <run_id>] --json
```

`devflow init` generates both `devflow.yaml` and an `AGENTS.md` template (unless `--no-agents` is passed or `AGENTS.md` already exists) defining the `devflow` + `superpowers` 5-stage pairing, single-source-of-truth rules, and `DEVFLOW_ACTOR=agent` convention. Follow `AGENTS.md` when present in a workspace.

If `devflow.yaml` already exists, inspect current workspace and active run state instead of re-initializing:

```bash
devflow status --json
devflow run list --json
devflow run show --json
```

## Independent Execution Commands

- **Workspace + optional DUT probe:**
  ```bash
  devflow status [--netns <ns> | --host-net] --json
  ```
- **Source git operations (remote SSH when `prefer_remote: true`, or local):**
  ```bash
  devflow git [--remote | --local] [--allow-destructive] --json -- <git-args...>
  ```
  *(Destructive commands such as `reset --hard`, `checkout --`, `restore`, `clean -f`, `push --force`, `commit --amend`, `branch -D`, and `rebase` are blocked with exit code `2` unless `--allow-destructive` is explicitly requested by a human operator.)*
- **Build + log triage:**
  ```bash
  devflow build [--profile <p>] [--clean] [--env <e>] [--triage] [--extra "<args>"] --json
  ```
- **Deploy / DUT firmware upgrade:**
  ```bash
  devflow deploy [--image <path>] [--no-reboot] [--allow-same-bank] [--timeout <s>] [--port <p>] [--netns <ns> | --host-net] --json
  ```
- **Verification (single suite, probe/stats, or all suites):**
  ```bash
  devflow verify [--suite <name> | --all-suites] [--probe | --stats | --scenario <target>] [--netns <ns> | --host-net] [--extra "<args>"] --json
  ```
- **End-to-end pipeline (`status -> build -> deploy -> verify`):**
  ```bash
  devflow pipeline [--profile <p>] [--clean] [--triage] [--skip-deploy] [--suite <name> | --all-suites] [--scenario <target>] [--netns <ns> | --host-net] --json
  ```

## 5-Stage Lifecycle & Formal Checkpoints

Run directories live under `.devflow/runs/<run_id>/` with `state.json`, `01_requirements.md`, `02_plan.md`, `evidence/`, `05_acceptance_report.md`, and `05_acceptance_report.json`.

1. Edit `01_requirements.md` and submit `analyze`:
   ```bash
   devflow stage start analyze --json
   devflow stage submit analyze --note "Requirements documented" --json
   ```
2. Wait for human approval before continuing formal gates:
   ```bash
   devflow stage approve analyze --by "<reviewer>" --note "Approved" --json
   ```
3. Repeat for `plan` (`02_plan.md`), run `build` (`develop`) and `deploy`/`verify` (`test`), then generate the acceptance report and inspect metrics/drift:
   ```bash
   devflow report generate [--format both|md|json] [--output <dir>] --json
   devflow metrics [run_id] [--all] --json
   ```

Note: Running `stage reject <stage> --reason "<why>"` or executing a newer `build` / `deploy` after `test` or `report` passed automatically marks downstream completed stages as `stale`. Re-run `verify` before generating a passing report.

## Exit Code Handling

| Exit Code | Error Kind | Agent Action |
| :--- | :--- | :--- |
| `0` | - | Success; inspect `data` in the JSON payload. |
| `1` | `execution` / `runtime` | Read `error.message`, `triage_findings`, or suite `failures`; diagnose and fix before retrying. |
| `2` | `config` / `privilege` / `cli` | Fix `devflow.yaml` / `devflow.local.yaml` / CLI flags, or request host sudoers (`NOPASSWD`) setup from a human. |
| `3` | `gate_blocked` | Stop and ask the human reviewer to inspect artifacts and approve blocked stages (`devflow stage approve ...`), or provide explicit `--force --reason`. |
| `4` | `connectivity` | Target DUT or remote build host is unreachable or SSH auth failed; report connectivity issue and check network/credentials. |
