# devflow Comprehensive Overview: From SDLC Fundamentals to AI-Assisted Delivery

> **Language:** English (canonical) | [Tieng Viet (Vietnamese)](overview.vi.md)
>
> **Audience:** Engineering leaders, project stakeholders, software/firmware engineers, and AI-assisted development teams.

---

## Executive Summary

Modern software and embedded-system delivery rarely fails because engineers cannot write code fast enough; it fails at the seams between **intent, execution, verification, and proof**. As AI coding agents accelerate code generation across multi-repository workspaces, those seams widen: agents can modify files across repositories in seconds, yet still skip problem analysis, run destructive commands, rely on stale test results, or declare completion without reproducible verification evidence.

`devflow` is a standalone, deterministic, vendor-neutral CLI toolkit that provides the **execution and governance backbone** across the five stages of the Software Development Lifecycle (`analyze -> plan -> develop -> test -> report`). Rather than embedding LLM logic inside the build/test harness, `devflow` exposes a strict, machine-readable contract (`--json`, `schema_version: 1`, semantic exit codes `0..4`) that both human engineers and external AI coding agents can drive safely.

When paired with structured cognitive/process skills such as **superpowers** (brainstorming, planning, TDD, systematic debugging, code review, and verification discipline), `devflow` closes the full engineering loop: **superpowers** governs *how* work is thought through and designed, while **devflow** governs *how* work is executed, verified, gated, and audited.

| Stakeholder Concern | Traditional Risk | AI-Era Amplified Risk | How `devflow` Addresses It |
| :--- | :--- | :--- | :--- |
| **Delivery predictability** | Ad-hoc scripts break across machines and repos | Agents improvise fragile shell commands | Unified 5-layer config (`devflow.yaml` + local overrides) and `--dry-run` previews |
| **Quality & release safety** | Passing tests accidentally paired with newer code | Agents claim completion from stale or partial runs | Automatic `STALE` invalidation on new builds/deploys + git drift detection |
| **Governance & compliance** | Informal approvals and missing test artifacts | Agents bypass human review or overwrite history | Human-in-the-loop gates (exit code `3`), destructive git guard, `--force --reason` audit trail |
| **Operational visibility** | Hard to measure rework or cycle bottlenecks | No separation between human vs. agent actions | Append-only `events.jsonl` (`actor`, `duration_ms`, `exit_code`) + `devflow metrics` |

---

## 1. Fundamentals of the Software Development Lifecycle (SDLC)

At its core, every reliable engineering change -- whether a Python microservice, a web UI feature, or a carrier-grade gateway firmware release -- passes through five causally linked phases:

```mermaid
flowchart LR
    A["1. Analyze (Problem & Criteria)"] --> B["2. Plan (Design & Test Strategy)"]
    B --> C["3. Develop (Code, Build & Triage)"]
    C --> D["4. Test (Deploy & Multi-Suite Verify)"]
    D --> E["5. Report (Traceable Acceptance)"]
    D -. "Defect / Regression" .-> C
    E -. "Rejected / Scope Change" .-> A
```

1. **Analyze (`analyze`):** Define the problem statement, boundaries, constraints, and objective acceptance criteria. *Why it matters:* unclear requirements guarantee wasted implementation effort downstream.
2. **Plan (`plan`):** Translate requirements into architecture, module interfaces, risk mitigations, and a concrete verification plan. *Why it matters:* catching structural flaws on paper is orders of magnitude cheaper than fixing them after hardware integration.
3. **Develop (`develop`):** Implement code changes, manage source control cleanly, compile/build artifacts, and triage compiler or build errors. *Why it matters:* reproducible builds and structured triage keep iteration fast and debuggable.
4. **Test (`test`):** Deploy or flash the newly built artifact onto the target environment (or Device Under Test) and execute automated verification suites (unit, network-lab, REST API, frontend). *Why it matters:* verification proves behavior on the actual artifact, not just in theory.
5. **Report (`report`):** Aggregate requirements, approvals, build/deploy records, test results, and drift checks into a single traceable acceptance record. *Why it matters:* stakeholders and release managers need objective evidence -- not verbal assurances -- before shipping.

### The Methodological Challenge: Rigor vs. Speed

Classic SDLC models often force an uncomfortable trade-off:
- **Pure Stage-Gate / V-Model** provides strong traceability and compliance for safety-critical or embedded systems, but feels rigid when every small compile-and-test iteration is blocked by paperwork.
- **Pure Ad-Hoc / Unstructured Iteration** moves quickly at first, but loses traceability, mixes stale test logs with fresh code, and makes release sign-off error-prone.

`devflow` intentionally synthesizes both methodologies:
- **Iterative CI/Verification in the inner loop:** Execution commands (`status`, `git`, `build`, `deploy`, `verify`, `pipeline`) are **non-blocking**, allowing fast code-build-flash-test cycles.
- **Stage-Gate / V-Model in the acceptance loop:** Formal checkpoints (`require_approval`), automatic `STALE` invalidation, and `report generate` enforce strict traceability before a change can be signed off.

---

## 2. The Reality Gap: Developer Pain Points in the AI Era

### 2.1 Classic Multi-Repository and Environment Friction

In real-world systems -- especially multi-repo stacks spanning firmware, web UI, network lab tooling, and external API validators -- engineers routinely hit operational bottlenecks:

- **Toolchain fragmentation:** Git lives in one directory, cross-compilation runs on a remote SSH build server, device flashing requires a Linux network namespace (`netns`) with root privileges, and verification spans separate `pytest` virtualenvs and Node/Vite toolchains.
- **Shared-filesystem traps (SMB/CIFS/NFS):** Running local `git` or package managers directly against network-mounted source trees triggers slow re-indexing, noisy `100755` file-mode diffs, and broken symlinks.
- **Privilege and ownership collisions:** Running an entire workflow under `sudo` corrupts SSH key access, alters git config resolution, and leaves root-owned build/log directories behind.
- **Untracked manual steps:** Engineers run ad-hoc terminal commands, copy-paste terminal snippets into tickets, and struggle to reproduce which commit produced which test result two weeks later.

### 2.2 New Failure Modes Amplified by AI Coding Agents

AI coding agents drastically lower the cost of generating edits, which shifts the bottleneck from *typing speed* to *control, verification, and trust*. Without deterministic guardrails, five new failure modes appear quickly:

1. **Jumping straight into code:** Left unchecked, an agent starts editing files before confirming requirements, architecture constraints, or test criteria.
2. **"Completion hallucinations" and stale evidence:** An agent runs tests, tweaks "one small line" afterward, and reports all tests passing -- even though the passing run belongs to an earlier commit or binary.
3. **Destructive or unsafe side effects:** In an attempt to resolve a merge conflict or dirty tree, an agent may invoke `git reset --hard`, `git clean -fd`, `git commit --amend`, or `git push --force`, destroying unbacked work.
4. **Brittle CLI parsing and hung loops:** Interactive password prompts (`ssh` or `sudo`), mixed ANSI color codes on `stdout`, and inconsistent exit codes cause automated agent loops to stall or misinterpret failures as successes.
5. **Audit and attribution blindness:** Engineering leads cannot tell which commands were run by humans versus AI agents, how many retries were needed before a build passed, whether human gates were bypassed, or whether the workspace drifted after the last passing verification.

---

## 3. How `devflow` Solves These Problems

### 3.1 Cause-and-Effect Solution Map

| Pain Point (Cause) | Operational Risk (Effect) | `devflow` Mechanism (Solution) |
| :--- | :--- | :--- |
| Fragmented multi-repo build, flash, and test commands | Fragile scripts, onboarding drag, inconsistent runs | Single CLI orchestrating pluggable `source`, `build`, `deploy`, `verify` (multi-suite), and `report` adapters via `devflow.yaml` |
| Slow/noisy SMB/CIFS mounts for source repos | Broken git status, slow local builds/lints | `prefer_remote: true` on `devflow git` and `remote_ssh` build/verify execution over non-interactive SSH |
| Root vs. non-root permission clashes | Broken `~/.ssh` access, root-owned artifacts | Non-root execution with selective `SudoRunner` (`sudo -n`) strictly scoped to `--netns` / lab commands |
| Interactive SSH/sudo prompts hanging automation | Deadlocked CI or agent loops | `-o BatchMode=yes` SSH + `sudo -n` fail-fast mapped cleanly to exit codes `4` and `2` |
| Destructive git commands by humans or agents | Lost commits or overwritten working trees | Built-in destructive git guard blocking unsafe subcommands (exit code `2`) unless `--allow-destructive` is explicitly requested |
| Stale test results paired with newer code | False-positive acceptance reports and regressions | Automatic `STALE` downstream invalidation on new `build`/`deploy` or `stage reject`, plus `GitFingerprint` drift detection |
| Agents skipping human approval gates | Unreviewed specs or premature sign-offs | Configurable `require_approval` gates raising `GateBlockedError` (exit code `3`); overrides require `--force --reason` and leave a visible warning banner |
| Unparseable terminal output for AI agents | Misread pass/fail states | `--json` single-object `schema_version: 1` envelope on `stdout`, `devflow schema --json` introspection, and semantic exit codes `0..4`, `130` |
| No visibility into AI vs. human workflow efficiency | Blind process management | Append-only `events.jsonl` (`--actor` / `DEVFLOW_ACTOR`, `duration_ms`, `git_head`, `git_dirty`) surfaced via `devflow metrics` |

### 3.2 Dual-Mode Execution & `STALE` Invalidation State Machine

`devflow` separates **day-to-day execution** from **formal acceptance gating**:

- **Independent execution:** `devflow status`, `git`, `build`, `deploy` (`upgrade`), `verify`, and `pipeline` execute freely at any time. If a work-item run is active (or `--run <id>` is specified) and `--dry-run` is off, evidence JSONs are captured automatically under `.devflow/runs/<run_id>/evidence/`.
- **Formal gates and automatic invalidation:** When a formal run is tracked, upstream rejections or newer builds/deployments automatically invalidate downstream passed stages so stale verification can never silently pass `report generate`.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> in_progress : stage start / edit artifact
    in_progress --> awaiting_approval : stage submit (approval required)
    in_progress --> passed : stage submit (no approval) / execution ok
    in_progress --> failed : build or verify failed
    failed --> passed : fix and re-run ok
    awaiting_approval --> approved : stage approve --by reviewer
    awaiting_approval --> in_progress : stage reject --reason
    approved --> stale : upstream stage rejected
    passed --> stale : newer build/deploy or upstream reject
    stale --> passed : re-run verify and pass
    stale --> approved : re-submit and re-approve
```

### 3.3 Architectural Pillars (Why It Scales Without Becoming Script Glue)

As detailed in [Architecture](architecture.md) and the [Hexagonal Architecture Guide](hexagonal-architecture-guide.md), `devflow` enforces four engineering invariants:

1. **Hexagonal (Ports-and-Adapters) Layering:** Dependencies point strictly inward (`cli/presentation -> application -> ports + adapters -> domain <- config & infra`). Domain models are frozen dataclasses (`@dataclass(frozen=True)`), and third-party adapters can be registered via Python `importlib.metadata` entry points (`devflow.source`, `devflow.build`, `devflow.deploy`, `devflow.verify`, `devflow.report`).
2. **Contract-First Cross-Repo Decoupling:** `devflow` never imports Python internals from sibling tools such as `netlab` or external API validators. All coordination flows over subprocess CLIs and `schema_version: 1` JSON payloads, keeping repositories independently versioned and testable.
3. **5-Layer Configuration with Strict Sanitization:** Settings merge in deterministic precedence -- `built-in defaults < devflow.yaml (tracked, portable) < devflow.local.yaml (gitignored, machine-specific) < DEVFLOW_* env vars < CLI flags` -- with fail-fast unknown-key rejection (exit code `2`).
4. **Atomic Persistence and Clean Interrupts:** Every state file, evidence record, and report is written via `temp-file -> flush -> fsync -> os.replace()`, preventing half-written JSON on crashes or `Ctrl+C` (exit code `130`).

### 3.4 `devflow` CLI vs. `devflow` Agent Skill (`SKILL.md`)

`devflow` works for humans out of the box, and ships a companion agent skill ([SKILL.md](../skills/devflow/SKILL.md)) so AI coding assistants operate it reliably:

| Dimension | `devflow` CLI (Mechanical Enforcement) | `devflow` Skill (`SKILL.md`, Behavioral Protocol) |
| :--- | :--- | :--- |
| **Role** | Enforces state transitions, guards, execution, evidence persistence, and exit codes | Teaches the AI agent *how* and *when* to invoke `devflow` safely |
| **Discovery** | Exposes `devflow schema --json` catalog | Instructs the agent to introspect schema once before acting |
| **Output & Audit** | Emits single-object JSON on `stdout`; logs `actor` into `events.jsonl` | Mandates `--json` and `DEVFLOW_ACTOR=agent` on every call |
| **Safety** | Blocks destructive git (exit `2`) and unapproved reports (exit `3`); supports `--dry-run` | Requires `--dry-run` preview when state is uncertain; forbids `--force` without explicit human direction |
| **Recovery** | Returns typed errors (`execution`, `config`, `privilege`, `gate_blocked`, `connectivity`) | Maps each exit code (`0..4`) to exact agent behavior (diagnose, fix config, pause for human, report network issue) |

---

## 4. Combining `devflow` with `superpowers`: Closing the Thinking-to-Execution Loop

### 4.1 Orthogonal Separation of Concerns: Process vs. Execution

`devflow` deliberately does **not** dictate how an engineer or AI agent reasons about software design, writes unit tests, or hunts down root causes. Conversely, **superpowers** (a structured library of engineering process skills) enforces *cognitive and engineering discipline* -- brainstorming before coding, writing explicit plans, TDD, systematic root-cause debugging, code review, and demanding fresh verification before declaring success -- but does not itself know how to SSH-build firmware, flash a hardware DUT in a network namespace, orchestrate multi-suite tests, or lock acceptance gates.

Combining them establishes a clean **Process vs. Execution** boundary:

```mermaid
flowchart TD
    subgraph SP["superpowers (Cognitive & Process Discipline)"]
        S1["brainstorming & writing-plans"]
        S2["TDD / executing-plans / systematic-debugging"]
        S3["requesting-code-review & verification-before-completion"]
        S4["finishing-a-development-branch"]
    end

    subgraph DF["devflow (Deterministic Execution & Governance)"]
        D1["run create / stage submit / approve (Gate: Exit 3)"]
        D2["devflow git / build --triage (Develop Evidence)"]
        D3["devflow deploy / verify --all-suites (Test Evidence + STALE)"]
        D4["devflow report generate / metrics (Acceptance & Audit)"]
    end

    S1 -- "Produces vetted spec & plan" --> D1
    S2 -- "Drives safe source & build loop" --> D2
    S3 -- "Requires fresh objective proof" --> D3
    S4 -- "Validates clean integration" --> D4
```

### 4.2 Stage-by-Stage Collaboration Matrix

| SDLC Stage | `superpowers` Responsibility (How to Think & Work) | `devflow` Responsibility (How to Execute & Prove) |
| :--- | :--- | :--- |
| **1. Analyze** | `brainstorming`: clarify problem, constraints, edge cases, and non-goals before touching code | Initialize work-item run, anchor requirements artifact, enforce human approval gate (`exit 3`) |
| **2. Plan** | `writing-plans`: break work into verifiable tasks, interfaces, and test cases | Track plan approval checkpoint (`stage submit/approve plan`) before acceptance |
| **3. Develop** | `test-driven-development`, `executing-plans` / `subagent-driven-development`, `systematic-debugging`: write clean code and debug from root cause | Execute `devflow git` (remote-safe, destructive-guarded) and `devflow build --triage`, capturing build/triage evidence automatically |
| **4. Test** | `requesting-code-review`, `verification-before-completion`: reject unverified completion claims | Execute `devflow deploy` (DUT upgrade) and `devflow verify` (`netlab`, `api`, `frontend`), invalidating stale evidence whenever code/artifacts change |
| **5. Report** | `finishing-a-development-branch`: ensure clean branch state and integration readiness | Generate `05_acceptance_report.{md,json}`, run git drift check, and summarize `devflow metrics` |

### 4.3 Why Combined Beats Either Alone (`1 + 1 > 2`)

| Setup | What Works Well | Remaining Blind Spot |
| :--- | :--- | :--- |
| **`devflow` alone** | Safe builds, reproducible multi-suite verification, gates, audit trail | Agent may still jump into coding with weak design, skip TDD, or guess fixes during debugging |
| **`superpowers` alone** | High design quality, disciplined debugging, strict verification mindset | No standardized multi-repo SSH/netns execution, no automatic `STALE` invalidation, no persistent `events.jsonl` or acceptance report |
| **`devflow` + `superpowers`** | High-quality design and root-cause discipline backed by deterministic multi-repo execution, tamper-evident gates, and automated proof | Requires simple coordination rules (below) to avoid duplicating docs or misusing local git on remote mounts |

### 4.4 Practical Coordination Rules

To keep the combined workflow lightweight and conflict-free:

1. **Avoid duplicate specs and plans:** Open a formal 5-stage `devflow run` only when ticket traceability or an acceptance report is needed. When both are active, let `.devflow/runs/<id>/01_requirements.md` and `02_plan.md` reference the approved `superpowers` design/plan document instead of maintaining two copies.
2. **Respect filesystem boundaries for git worktrees:** Use `superpowers` git worktrees (`using-git-worktrees`) only on local Linux repositories. For SMB/CIFS-mounted repositories (such as remote firmware or frontend trees), perform all git inspection, branching, and commits through `devflow git --json -- ...`.
3. **Separate raw evidence aggregation from stakeholder sign-off formatting:** Use `devflow report generate --json` to assemble authoritative run evidence and drift checks; if your organization requires a dedicated QA sign-off template for tickets, populate it directly from `devflow` evidence rather than manually re-typing console output.

---

## 5. End-to-End Walkthrough: A Feature From Idea to Acceptance Report

Consider a realistic multi-repo work item `WI-2026-042`: **adding a remote syslog configuration feature** spanning a backend firmware repo, a web frontend, a network lab (`netlab`), and an external REST API validator (`api-validator`).

```mermaid
sequenceDiagram
    actor Human as Engineer / Reviewer
    participant AI as AI Agent (superpowers + devflow skill)
    participant DF as devflow CLI
    participant Env as Build Host / DUT / Test Suites

    Human->>AI: Request feature WI-2026-042
    AI->>Human: Brainstorm scope & produce design/plan (superpowers)
    AI->>DF: devflow run create ... && stage submit analyze & plan --json
    DF-->>AI: awaiting_approval (report gate = exit 3)
    Human->>DF: devflow stage approve analyze & plan --by tech-lead
    AI->>DF: devflow git --json -- status -s
    AI->>DF: devflow build --env dev --triage --json
    DF->>Env: Remote SSH build + artifact check
    Env-->>DF: Build OK + evidence/build_*.json
    AI->>DF: devflow deploy --netns ns-pc --json
    DF->>Env: netlab dut upgrade (bank switch + reboot check)
    AI->>DF: devflow verify --all-suites --json
    DF->>Env: Run netlab + api + frontend suites
    Env-->>DF: API test fails (exit 1)
    AI->>AI: Root-cause fix (systematic-debugging + TDD)
    AI->>DF: devflow build --json (marks test & report STALE)
    AI->>DF: devflow deploy && devflow verify --all-suites --json
    Env-->>DF: All suites pass (exit 0)
    AI->>DF: devflow report generate --json && devflow metrics --json
    DF-->>Human: 05_acceptance_report.md/.json + drift/metrics summary
```

### Key Moments Demonstrated in This Walkthrough

1. **Human gate protection (Exit Code `3`):** Even if an agent accidentally runs `devflow report generate --json` before `analyze` and `plan` are approved, `devflow` blocks with exit code `3` (`gate_blocked`) and the agent pauses for human sign-off.
2. **Real failure recovery (Exit Code `1`):** When the API suite fails, `devflow` preserves JUnit XML, HTML reports, and packet captures inside `.devflow/runs/WI-2026-042/evidence/`. The agent switches to `systematic-debugging`, fixes the root cause, and rebuilds.
3. **Zero silent stale passes:** Executing the rebuild after a fix automatically transitions any prior `test` and `report` statuses to `stale`. The agent cannot generate a passing acceptance report until the new binary is deployed and `verify` passes again on the fresh artifact.
4. **Traceable closure:** `devflow report generate` outputs `05_acceptance_report.md` and `05_acceptance_report.json` with exact commit fingerprints, approval records, suite pass counts, and drift status (`drifted: false`).

---

## 6. Adoption Guide, Anti-Patterns, and Measuring Effectiveness

### 6.1 Choosing the Right Mode

| Situation | Recommended Mode | Typical Commands |
| :--- | :--- | :--- |
| Quick investigation, local compile check, or DUT health probe | **Independent Toolkit Mode** (no run needed) | `devflow status`, `devflow build --triage`, `devflow verify --probe` |
| Daily multi-repo iteration (edit -> build -> flash -> targeted test) | **Independent Pipeline Mode** | `devflow pipeline --suite api --scenario tests/api/service/` |
| Feature delivery, release candidate, bugfix requiring QA sign-off, or AI-driven ticket | **Full 5-Stage Governed Run** (`devflow` + `superpowers`) | `run create` -> `stage submit/approve` -> `pipeline --all-suites` -> `report generate` -> `metrics` |

### 6.2 Common Anti-Patterns and Guardrails

1. **Using `--force` as a routine shortcut:** Overriding blocked gates defeats traceability and stamps permanent warnings into `05_acceptance_report.md`. Reserve `--force --reason "..."` strictly for human-authorized emergencies.
2. **Bypassing `devflow git` on SMB/CIFS mounts:** Running local `git` directly on network-mounted repos introduces `100755` mode noise and slow indexing. Always route through `devflow git --json -- ...` (or `--repo <name>`).
3. **Running `devflow` as `root`:** Doing so breaks user SSH keys and leaves root-owned `.devflow/` files. Always run as a regular user and configure scoped `NOPASSWD` sudoers for `use_sudo: "auto"`.
4. **Committing machine-specific settings into `devflow.yaml`:** Hardcoding SSH hosts, local binary paths, or credentials breaks portability and leaks environment details. Keep them exclusively in gitignored `devflow.local.yaml`.
5. **Ignoring git drift warnings before sign-off:** If `devflow run show` or `devflow metrics` reports `drifted: true` (HEAD moved or working tree became dirty after the last passing `verify`), commit cleanly and re-verify before closing the ticket.

### 6.3 Measuring Engineering and AI Effectiveness (`devflow metrics`)

Every non-dry-run command appends a structured record to `.devflow/events.jsonl` (or per-run event logs). Running `devflow metrics [run_id] [--all] --json` turns raw execution history into actionable indicators for both engineers and leadership:

| Metric Category | Key Fields | What It Reveals |
| :--- | :--- | :--- |
| **Execution quality** | `first_pass`, `attempts_to_first_pass`, `retries` (per `build` / `deploy` / `verify`) | Whether specs, TDD, and pre-checks are reducing compile/test rework |
| **Cycle time** | `avg_duration_ms`, per-stage `span_seconds` | Where delivery time is actually spent (build vs. flash vs. test suites vs. review wait) |
| **Human vs. AI collaboration** | `actor_counts` (`human` vs. `agent` via `DEVFLOW_ACTOR`) | Degree of safe AI delegation across runs |
| **Governance health** | `gate_blocks`, `rejections`, `force_events`, `stale_transitions` | How often gates catch premature work, how often reviews reject plans, and whether overrides are abused |
| **Release integrity** | `drift.drifted`, `last_verify_git_head`, `current_git_dirty` | Whether the tested artifact still matches the current repository state |

---

## 7. Further Reading

- [Architecture](architecture.md) -- Hexagonal layers, 5-stage state machine, `netlab` JSON contract, and plugin entry points.
- [Hexagonal Architecture Guide](hexagonal-architecture-guide.md) -- Deep dive into `devflow`'s ports-and-adapters design patterns.
- [Setup and Usage Guide](setup-and-usage.md) -- Installation, `sudo`/`SSH` setup, multi-repo presets, and troubleshooting.
- [Configuration Reference](configuration.md) -- 5-layer precedence, `devflow.local.yaml`, `DEVFLOW_*` overrides, and adapter options.
- [AI Agent Usage Guide](ai-agent-usage.md) -- `--json` contract (`schema_version: 1`), exit codes, and approval checkpoints.
- [Companion Agent Skill](../skills/devflow/SKILL.md) -- Ready-to-load `SKILL.md` for AI coding agents driving `devflow`.
