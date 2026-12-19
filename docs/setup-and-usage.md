# Setup and Usage Guide

This guide walks through installing, configuring, and operating `devflow` -- both standalone for ordinary software projects and integrated with `netlab` and an external REST API `pytest` validator for end-to-end firmware workflows.

---

## 1. Prerequisites and Installation

### System Requirements
- **OS:** Linux (required for `netlab` network namespaces; standalone `devflow` runs on any POSIX environment with Python `>= 3.10`).
- **Python:** `>= 3.10` with `pyyaml>=6.0` (and `pytest>=8.0` for running tests).
- **Tools:** `git`, OpenSSH client (`ssh`, `scp`), and `sudo` (only when invoking `netlab` inside Linux network namespaces).

### Install `devflow`

From the `devflow` repository root, create a virtual environment and install in editable mode (works cleanly on Linux distributions that enforce PEP 668 / `externally-managed-environment`):

```bash
cd /path/to/workspace/devflow
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

If you are working offline and already have `setuptools`, `pyyaml`, and `rich` installed in your system Python, create the virtual environment with `--system-site-packages` instead:

```bash
cd /path/to/workspace/devflow
python3 -m venv --system-site-packages .venv
.venv/bin/pip install --no-build-isolation --no-deps -e .
```

Verify the CLI (with `.venv` activated, or directly via `.venv/bin/devflow`):

```bash
devflow schema --json
```

You can also invoke `devflow` directly from source without installing:

```bash
PYTHONPATH=/path/to/workspace/devflow/src python3 -m devflow schema --json
```

### Install `netlab` (Optional -- For Firmware / Network-Lab Workflows)

```bash
cd /path/to/workspace/netlab
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
netlab diagnose
```

If you also use an external REST API validation repository (for example `../api-validator`), install it in its own virtualenv (e.g., `../api-validator/.venv/bin/pytest`) and point `devflow.yaml`'s `api` verify suite directly at that binary path.

---

## 2. Privilege and SSH Setup

### Non-Root Execution Model
`devflow` is designed to run **as your regular non-root user**. Running non-root keeps your `~/.ssh` keys, local `git` identity, and `.devflow/runs/` artifact ownership intact.

When `devflow` invokes `netlab dut ... --netns <ns>` or live `netlab` `pytest` scenarios that require root privileges, the `netlab_dut` and `netlab` adapters wrap only those specific sub-invocations with `sudo -n` (non-interactive sudo) when `use_sudo: "auto"` is configured.

### Configure Non-Interactive `sudo` (For `--netns` / Live `netlab`)

Because `sudo -n` fails fast instead of hanging on a password prompt (critical for `--json` and AI agents), add a scoped `NOPASSWD` rule via `sudo visudo -f /etc/sudoers.d/devflow-netlab` replacing paths with your actual binary paths (`which netlab`, `which pytest`):

```text
# Allow non-interactive netlab and pytest execution for lab verification
<your-user> ALL=(root) NOPASSWD: /home/<your-user>/.local/bin/netlab, /usr/bin/pytest
```

Verify without entering a password:

```bash
sudo -n /home/<your-user>/.local/bin/netlab --profile physical status --json
```

### Configure Passwordless SSH (`BatchMode=yes`)

Both `devflow`'s `remote_ssh` build adapter and `netlab`'s `ssh-generic` DUT adapter use OpenSSH with `-o BatchMode=yes` (never prompts for interactive passwords):

```bash
# Copy your SSH key to the remote build host
ssh-copy-id -p 2222 builder@build.example.internal

# Verify non-interactive SSH connectivity
ssh -o BatchMode=yes -p 2222 builder@build.example.internal "echo OK"
```

---

## 3. Project Configuration

`devflow` loads configuration in 5 layers (lowest to highest precedence):

1. Built-in defaults
2. `<project_root>/devflow.yaml` (tracked, portable, vendor-neutral)
3. `<project_root>/devflow.local.yaml` (gitignored, machine-specific SSH hosts, keys, and local paths)
4. Environment variables (`DEVFLOW_*`)
5. CLI flags (`--profile`, `--netns`, `--host-net`, `--suite`, etc.)

### Scenario A: Pure Python or Generic Project

```bash
cd /path/to/my-python-project
devflow init --preset python
# Or for Makefile / shell projects:
# devflow init --preset generic
```

Edit `devflow.yaml` if needed (for example, `build.options.build_cmd_template` and `verify.options.default_args`).

### Scenario B: 3-Repo Firmware + `netlab` + External REST API Validator

Typical sibling workspace layout:

```text
workspace/
+-- firmware-repo/     # Firmware source tree (git) & build output mount
+-- netlab/            # Network topology, DUT upgrade (`netlab dut`), network scenarios
+-- api-validator/     # External pytest REST API suite with its own .venv
\-- devflow/           # Standalone devflow CLI package
```

#### Step 1: Configure `netlab` DUT Profile (`netlab/configs/profiles/physical.local.yaml`)

Create or update gitignored `netlab/configs/profiles/physical.local.yaml` with your test NICs and `ssh-generic` DUT commands:

```yaml
topology:
  wan_if: "enx001122334455"
  lan_if: "enx66778899aabb"
  stb_if: "enxccddeeff0011"

dut:
  platform: "ssh-generic"
  host: "192.168.1.1"
  user: "root"
  port: 22
  key_path: "~/.ssh/id_dut"
  netns: "ns-pc"
  http_port: 8088
  remote_tmp_dir: "/var/tmp"
  probe_tools: ["curl", "ip", "ss", "ping"]
  bootstate_cmd: "/usr/bin/bootstate_tool"
  bootstate_bank_regex: "Booted\\s+Partition:\\s*([A-Za-z0-9_-]+)"
  bootstate_seq_regex: "sequence\\s+number:\\s*([0-9]+)"
  flash_cmd_template: "/usr/bin/fw_flasher {remote_image} && /usr/bin/bootstate_tool commit"
  flash_success_markers: ["Image flash complete", "Commit completed"]
  # Optional local hook to unwrap/decrypt an image into {output} before serving:
  # image_prepare_cmd: "/path/to/prepare_image.sh {input} {output}"
```

Verify `netlab` DUT reachability directly first:

```bash
# If topology is deployed in ns-pc:
sudo netlab --profile physical dut probe --netns ns-pc --json

# Or directly from host network stack (no sudo required):
netlab --profile physical dut probe --host-net --json
```

#### Step 2: Initialize `devflow.yaml` (Tracked, Portable)

In your working project directory (or workspace hub directory):

```bash
devflow init --preset firmware-suite
```

This creates a portable `devflow.yaml` connecting:
- `source` (`git`) -> `../firmware-repo`
- `build` (`remote_ssh`) -> build/clean/triage templates and artifact path template
- `deploy` (`netlab_dut`) -> `netlab dut upgrade --json`
- `verify.suites.netlab` (`netlab`) -> DUT probe/stats and `netlab` network scenarios
- `verify.suites.api` (`pytest`) -> external REST API test repository (`cwd`, `.venv/bin/pytest`, `--netns`/`--no-netns`, JUnit XML parsing, HTML report / PCAP artifacts under `{evidence_dir}`)

#### Step 3: Add Local Overrides (`devflow.local.yaml`, Gitignored)

Keep machine-specific SSH details and local binary paths out of git by placing them in `devflow.local.yaml`:

```yaml
source:
  options:
    repo_path: "../firmware-repo"
    remote_host: "build.example.internal"
    remote_port: 2222
    remote_user: "builder"
    remote_repo_path: "/home/builder/workspace/firmware"
    remote_log_glob: "build_logs/build_*.log"

build:
  options:
    host: "build.example.internal"
    port: 2222
    user: "builder"
    key_path: "~/.ssh/id_ed25519"
    remote_source_dir: "/home/builder/workspace/firmware"
    env_bootstrap: "source ~/.fw_build_env.sh"
    default_profile: "target_a"
    clean_cmd_template: "fw_clean {profile}"
    build_cmd_template: "fw_build --cwd {profile} {env_flag} {extra_args}"
    triage_cmd: "fw_triage --cwd"
    fetch_mode: "local_mount"
    local_artifact_template: "../firmware-repo/targets/{profile}/firmware_update.img"

deploy:
  options:
    netlab_bin: "/home/builder/.local/bin/netlab"
    netlab_profile: "physical"
    netlab_work_dir: "../netlab"
    default_netns: "ns-pc"
    use_sudo: "auto"

verify:
  suites:
    netlab:
      options:
        netlab_bin: "/home/builder/.local/bin/netlab"
        pytest_bin: "/usr/bin/pytest"
        netlab_profile: "physical"
        netlab_work_dir: "../netlab"
        scenario_root: "../netlab/tests/scenarios"
        default_netns: "ns-pc"
        use_sudo: "auto"
    api:
      options:
        cwd: "../api-validator"
        pytest_bin: "../api-validator/.venv/bin/pytest"
        test_root: "tests/api"
        default_args: ["-m", "api", "--profile", "dut.local"]
        netns_arg: "--netns"
        host_net_arg: "--no-netns"
        default_netns: "ns-pc"
        use_sudo: "never"
        junit_xml: true
        artifact_args:
          - "--html"
          - "{evidence_dir}/api_report.html"
          - "--self-contained-html"
          - "--pcap-dir"
          - "{evidence_dir}/pcap"
```

#### Step 4: Dry-Run Pre-Flight Check

Before touching any remote build host or hardware DUT, preview the exact commands:

```bash
devflow status --dry-run
devflow pipeline --dry-run
devflow verify --all-suites --dry-run
```

### Scenario C: Workspace-Hub Multi-Repository Setup (Firmware + Frontend + `netlab` + API Validator)

When a single feature spans multiple sibling repositories (for example, firmware backend + web frontend + network-lab scenarios + REST API validator), place `devflow.yaml` and `devflow.local.yaml` in the parent workspace directory (outside every child git repository) so child repos stay clean and a single work-item run aggregates evidence across all repositories:

```text
workspace/
+-- devflow.yaml        # Workspace hub configuration (portable)
+-- devflow.local.yaml  # Machine-specific SSH hosts, profiles, and binary paths
+-- .devflow/           # Shared 5-stage run state, evidence, and acceptance reports
+-- firmware-repo/      # Firmware source tree (git) & build output mount
+-- frontend/           # Web UI project (Node/Vite/TypeScript)
+-- netlab/             # Network lab & DUT operations (`netlab dut`)
+-- api-validator/      # External pytest REST API validator (.venv)
\-- devflow/            # Standalone devflow CLI package
```

Add a `frontend` verification suite alongside `netlab` and `api` under `verify.suites` in `workspace/devflow.yaml`:

```yaml
verify:
  default_suite: "netlab"
  suites:
    netlab:
      adapter: "netlab"
      enabled: true
      options:
        netlab_bin: "/home/builder/.local/bin/netlab"
        pytest_bin: "/home/builder/.local/bin/pytest"
        netlab_profile: "physical"
        netlab_work_dir: "/path/to/workspace/netlab"
        scenario_root: "/path/to/workspace/netlab/tests/scenarios"
        default_netns: "ns-pc"
        use_sudo: "auto"
    api:
      adapter: "pytest"
      enabled: true
      options:
        cwd: "/path/to/workspace/api-validator"
        pytest_bin: "/path/to/workspace/api-validator/.venv/bin/pytest"
        test_root: "tests/api"
        default_args: ["-m", "api", "--profile", "dut.local"]
        netns_arg: "--netns"
        host_net_arg: "--no-netns"
        default_netns: "ns-pc"
        use_sudo: "never"
        junit_xml: true
        artifact_args:
          - "--html"
          - "{evidence_dir}/api_report.html"
          - "--self-contained-html"
          - "--pcap-dir"
          - "{evidence_dir}/pcap"
    frontend:
      adapter: "command"
      enabled: true
      options:
        cwd: "/path/to/workspace/frontend"
        cmd_template: "sh -c 'npm run typecheck && npm run lint && npm run build:base'"
        probe_cmd: "sh -c 'node -v && npm -v'"
```

Run from anywhere using `--project-root /path/to/workspace` (or `cd /path/to/workspace`):

```bash
devflow --project-root /path/to/workspace status --dry-run
devflow --project-root /path/to/workspace verify --suite frontend
devflow --project-root /path/to/workspace verify --suite api --scenario tests/api/service/
devflow --project-root /path/to/workspace verify --all-suites
```

---

## 4. Daily Developer Usage (Manual Mode)

### Mode 1: Independent Ad-Hoc Toolkit Commands (No Run Required)

Every execution command works standalone without creating a work-item run or approving upstream stages:

```bash
# 1. Inspect local/remote git, build host, local artifact, and DUT state
devflow status
devflow status --host-net

# 2. Build firmware (with optional clean, build env, extra flags, or log triage)
devflow build
devflow build --profile target_a --clean --env dev --extra "-j16"
devflow build --triage

# 3. Flash firmware to DUT (deploy and upgrade are aliases)
devflow upgrade
devflow upgrade --image /path/to/firmware.img --netns ns-pc --timeout 240
devflow upgrade --no-reboot
devflow upgrade --allow-same-bank

# 4. Run DUT probe, runtime stats, or test suites
devflow verify --probe
devflow verify --stats
devflow verify --suite netlab --scenario wire_rate
devflow verify --suite api --scenario tests/api/service/
devflow verify --all-suites

# 5. Run end-to-end pipeline: status -> build -> deploy -> verify
devflow pipeline
devflow pipeline --skip-deploy --suite api --scenario tests/api/service/
devflow pipeline --all-suites

# 6. Capture full ANSI-stripped transcript to a log file
devflow -l logs/session.log pipeline --all-suites
```

### Mode 2: Full 5-Stage SDLC Lifecycle (`analyze -> plan -> develop -> test -> report`)

When you want traceable artifacts, approval checkpoints, and a formal Acceptance Report, create a work-item run:

```bash
# Create and activate a work item
devflow run create "Implement remote syslog API" --id WI-2026-042
devflow run list
devflow run show
```

This initializes `.devflow/runs/WI-2026-042/`:

```text
.devflow/runs/WI-2026-042/
+-- state.json
+-- 01_requirements.md
+-- 02_plan.md
+-- evidence/
|   +-- status_*.json
|   +-- build_*.json
|   +-- triage_*.json
|   +-- deploy_*.json
|   +-- verify_*.json
|   \-- <suite>_<ts>/        # netlab Scorecards/captures or pytest JUnit/HTML/PCAP
+-- 05_acceptance_report.md
\-- 05_acceptance_report.json
```

Step through the 5 stages:

```bash
# Stage 1: Analyze -- edit .devflow/runs/WI-2026-042/01_requirements.md
devflow stage start analyze
devflow stage submit analyze --note "Requirements finalized"
devflow stage approve analyze --by tech-lead --note "Scope approved"

# Stage 2: Plan -- edit .devflow/runs/WI-2026-042/02_plan.md
devflow stage start plan
devflow stage submit plan --note "Firmware + REST API test plan ready"
devflow stage approve plan --by tech-lead

# Stage 3: Develop -- build auto-records evidence on the active run
devflow build --env dev
# If build fails, inspect diagnostics:
devflow build --triage
# Optional formal submission of develop stage:
devflow stage submit develop

# Stage 4: Test -- deploy flashes DUT (marks prior test/report STALE), then verify runs suites
devflow upgrade --netns ns-pc
devflow verify --suite netlab --scenario wire_rate
devflow verify --suite api --scenario tests/api/service/
# Or run all suites at once:
devflow verify --all-suites

# Stage 5: Report -- aggregate all evidence into Markdown + JSON acceptance reports
devflow report generate
```

### Working with `STALE` Invalidation and Rejections

- If a reviewer rejects a stage (`devflow stage reject plan --reason "Missing IPv6 case"`), `plan` returns to `in_progress` and previously completed downstream stages (`develop`, `test`, `report`) automatically become `stale`.
- If you run a new `devflow build` or `devflow upgrade` after `test` already passed, `test` and `report` automatically become `stale` so stale verification evidence cannot silently pass acceptance.
- Running `devflow report generate` while any required stage is incomplete, `failed`, or `stale` exits with code `3` (`gate_blocked`).
- For emergency hotfixes or partial dry-runs, you may override explicitly:

```bash
devflow report generate --force --reason "Hotfix verification waived by release manager"
```

The override is recorded in `state.json`, highlighted in `05_acceptance_report.md`, and keeps `overall_passed: false` whenever verification evidence is missing or superseded.

---

## 5. AI Coding Agent Integration

`devflow` requires zero LLM configuration internally; external AI coding agents drive it directly via CLI.

### Install the Companion Agent Skill

Link or copy `devflow/skills/devflow/SKILL.md` into your agent's skills directory (adjust path for your CLI harness):

```bash
mkdir -p ~/.gemini/antigravity-cli/skills/devflow
ln -s /path/to/workspace/devflow/skills/devflow/SKILL.md \
      ~/.gemini/antigravity-cli/skills/devflow/SKILL.md
```

### Standard Agent Contract
1. **Introspect capabilities:** `devflow schema --json`
2. **Always pass `--json`:** stdout emits exactly one `schema_version: 1` JSON object with zero ANSI escapes; stderr carries optional `--verbose` diagnostics.
3. **Act on semantic exit codes:**
   - `0`: Success
   - `1`: Execution failure (build/deploy/verify failed -- run `devflow build --triage --json` or inspect `error.message`)
   - `2`: Configuration, privilege, or usage error (`ConfigError`, `PrivilegeError`)
   - `3`: Gate blocked or human approval required -- **pause and ask the human engineer to review and run `devflow stage approve <stage>`**
   - `4`: Remote build host or DUT connectivity/authentication error (`ConnectivityError`)

---

## 6. Troubleshooting

| Symptom / Exit Code | Likely Cause | Resolution |
| :--- | :--- | :--- |
| Exit `2` -- `Non-interactive sudo failed` | `sudo -n` prompted for password under `use_sudo: "auto"` | Add a `NOPASSWD` sudoers entry for `netlab` / `pytest`, or use `--host-net` if `netns` is not needed. |
| Exit `2` -- `Unknown option ...` | Typo in `devflow.yaml`, `devflow.local.yaml`, or `DEVFLOW_*` env var | Check valid keys in [Configuration Reference](configuration.md). |
| Exit `3` -- `GateBlockedError` on `report generate` | An upstream stage is unapproved, missing, `failed`, or `stale` after a newer build/deploy | Complete/approve the stage (`devflow run show` shows exact statuses), re-run `devflow verify`, or override intentionally with `--force --reason "..."`. |
| Exit `4` -- `ConnectivityError` | SSH key not authorized, host unreachable, or DUT reboot recovery timed out | Verify `ssh -o BatchMode=yes ...` manually, verify `netlab status` namespaces exist, or increase `--timeout`. |
| Exit `1` -- `Active bank did not switch` during `upgrade` | DUT rolled back to previous partition bank after reboot | Inspect DUT boot logs/image validity; pass `--allow-same-bank` only when intentionally flashing the same bank or single-bank target. |
| `netlab` profile `dut.netns` ignored | Explicit `default_netns` or `--host-net` set in `devflow.yaml` | Leave `default_netns: ""` in `devflow.yaml` (and omit `--netns`/`--host-net`) to inherit `netlab`'s profile `dut.netns`. |
