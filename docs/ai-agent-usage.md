# AI Agent Usage Guide

`devflow` is designed so external AI coding agents can drive every workflow step deterministically over the CLI without embedding LLM logic inside `devflow`.

## Schema Introspection (`devflow schema --json`)

Agents should start by querying the command catalog and exit-code contract:

```bash
devflow schema --json
```

The `data` object returns:

- `schema_version`: `1`
- `tool`: `"devflow"`
- `version`: package version string
- `stages`: `["analyze", "plan", "develop", "test", "report"]`
- `stage_statuses`: `["pending", "in_progress", "awaiting_approval", "approved", "passed", "failed", "stale", "skipped"]`
- `presets`: `["generic", "python", "firmware-netlab", "firmware-suite"]`
- `exit_codes`: mapping `"0"`..`"4"` to human descriptions
- `global_flags`: list of global CLI flags accepted before or after subcommands
- `commands`: catalog of subcommands, arguments, options, and aliases (`deploy` alias `upgrade`)

## JSON Output Contract (`--json`)

When `--json` is passed (before or after any subcommand):

- `stdout` receives **exactly one** valid JSON object with zero ANSI escape sequences.
- Even CLI argument syntax errors emit a valid JSON error envelope on `stdout` when `--json` is present.
- `stderr` remains silent unless `--verbose` (`-v`) is also set, in which case step diagnostics are prefixed on `stderr` without polluting `stdout`.

### Envelope Schema (`schema_version: 1`)

Success payload:

```json
{
  "schema_version": 1,
  "command": "build",
  "ok": true,
  "exit_code": 0,
  "data": {
    "run_id": "WI-101",
    "succeeded": true
  },
  "warnings": [],
  "error": null
}
```

Failure payload:

```json
{
  "schema_version": 1,
  "command": "report generate",
  "ok": false,
  "exit_code": 3,
  "data": {},
  "warnings": [],
  "error": {
    "kind": "gate_blocked",
    "message": "Report gate blocked by stages: analyze=awaiting_approval, plan=pending"
  }
}
```

Error `kind` values: `"cli"`, `"config"`, `"privilege"`, `"gate_blocked"`, `"connectivity"`, `"execution"`, `"runtime"`.

When `--dry-run` (`-n`) is active on execution commands (`status`, `build`, `deploy`, `verify`, `pipeline`), `data.dry_run` is `true` and `data.dry_run_commands` lists every shell/SSH/sudo/pytest command that would run.

## Semantic Exit Codes

| Exit Code | Enum Name | Meaning & Agent Recovery |
| :--- | :--- | :--- |
| `0` | `SUCCESS` | Operation succeeded. |
| `1` | `EXECUTION_ERROR` | Build, deploy, verification suite, or runtime error; inspect `data` / `error.message` / `triage_findings`. |
| `2` | `CONFIG_OR_PRIVILEGE_ERROR` | Invalid YAML/options/CLI usage (`ConfigError`) or `sudo -n` failure (`PrivilegeError`). Fix config or request `NOPASSWD` setup. |
| `3` | `GATE_BLOCKED` | Formal stage gate blocked or human approval required (`GateBlockedError`). Pause and request human review. |
| `4` | `CONNECTIVITY_ERROR` | Remote build host or DUT unreachable / SSH auth failed (`ConnectivityError`). Check connectivity/credentials. |

## Human-in-the-Loop Approval Checkpoints

By default (`workflow.require_approval: ["analyze", "plan"]`):

1. An AI agent drafts `01_requirements.md` and submits it:
   `devflow stage submit analyze --note "Draft complete" --json`
   This transitions `analyze` to `awaiting_approval`.
2. If the agent attempts `devflow report generate --json` before a human approves `analyze` and `plan`, `devflow` exits with **`3`** (`gate_blocked`).
3. The agent pauses and presents the artifact path to the human engineer. Once reviewed, the human (or authorized operator) runs:
   `devflow stage approve analyze --by "<reviewer>" --json`
4. Explicit gate overrides via `--force --reason "<why>"` are reserved for human-authorized exceptions and are permanently logged in `state.json` (`overrides`) and highlighted under `## Gate Override Warnings` in `05_acceptance_report.md`.

## Integrating `SKILL.md`

Copy or link [`skills/devflow/SKILL.md`](../skills/devflow/SKILL.md) into your AI coding assistant's skills directory (for example, `~/.agents/skills/devflow/SKILL.md` or project-local `.agents/skills/devflow/SKILL.md`) so agents automatically follow the `--json` contract, `--dry-run` safety pattern, and exit-code `3` approval checkpoints.
