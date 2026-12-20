# Agent Workflow Instructions (`devflow` + `superpowers`)

This repository uses **`devflow`** as its 5-stage development workflow state machine and evidence store (`analyze -> plan -> develop -> test -> report`).

When the **`superpowers`** skill plugin is available, pair its process skills with `devflow` stages as defined below. If `superpowers` is not installed, follow the `devflow` commands directly.

## Stage-to-Skill Pairing

| `devflow` Stage | `superpowers` Skill(s) | Required Output / Gate |
| :--- | :--- | :--- |
| **1. `analyze`** | `brainstorming` | Clarify requirements, trade-offs, and scope. Write directly to `.devflow/runs/<run_id>/01_requirements.md`, run `devflow stage submit analyze`, and wait for human approval. |
| **2. `plan`** | `writing-plans` | Design architecture, modules, and test strategy. Write directly to `.devflow/runs/<run_id>/02_plan.md`, run `devflow stage submit plan`, and wait for human approval. |
| **3. `develop`** | `test-driven-development`, `systematic-debugging`, `using-git-worktrees`, `subagent-driven-development` / `dispatching-parallel-agents` | Implement with tests first and root-cause debugging. Run `devflow build --json` (and `devflow deploy --json` when applicable). |
| **4. `test`** | `verification-before-completion`, `requesting-code-review` / `receiving-code-review` | Review code and docs, then run `devflow verify --json` (or `--all-suites`). Confirm actual passing output before claiming completion. |
| **5. `report` & finish** | `finishing-a-development-branch` | Run `devflow report generate --json` and `devflow metrics --json` (verify `drift.drifted` is `false`) before committing or opening a PR. |

## Core Rules (Anti-Conflict)

1. **Always set `DEVFLOW_ACTOR=agent` and pass `--json`:**
   - Every `devflow` invocation should emit structured JSON and attribute actions to `agent` in `.devflow/runs/<run_id>/events.jsonl` (so human vs. agent actions stay distinguishable in `devflow metrics`).
2. **Single source of truth for specs and plans:**
   - Write active work-item requirements and implementation plans directly into `.devflow/runs/<run_id>/01_requirements.md` and `02_plan.md`.
   - Do **not** create duplicate plan files under `docs/plans/` during an active run; promote finalized design docs into `docs/` only when requested or after completion.
3. **Single approval checkpoint per gate:**
   - Pause for human approval **only** at `devflow`'s configured gates (`analyze` and `plan`, exit code `3`). Check `devflow run show --json` before calling `stage approve` to avoid duplicate approvals.
   - Never pass `--force` to `stage submit` or `report generate` unless a human explicitly directs you and provides an audit `--reason`.
4. **No post-report drift:**
   - If you edit code or tests after running `devflow verify`, re-run `devflow verify --json` and `devflow report generate --json` before finalizing the commit.
   - Use `devflow metrics --json` (or `--all`) at the end of a work item to review retries, exit codes, gate blocks, and drift.
5. **Scope discipline for small fixes:**
   - For trivial one-line documentation or formatting edits, ad-hoc commands (`devflow verify`) or direct edits are fine; skip creating a full new work-item run unless traceability is requested.
