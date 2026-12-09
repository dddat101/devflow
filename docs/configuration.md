# Configuration Reference

`devflow` merges configuration from five layers with strict schema validation. Unknown top-level keys, unknown section keys, or unknown adapter `options` keys raise `ConfigError` (exit code `2`).

## 5-Layer Precedence

From lowest to highest precedence:

1. **Built-in defaults** (`schema_version: 1`, `workflow.state_dir: ".devflow"`, `workflow.require_approval: ["analyze", "plan"]`, `source: git`, `build: command`, `deploy: noop` disabled, `verify: command`, `report: markdown`).
2. **`<project_root>/devflow.yaml`** (or path passed via `--config <path>`): Tracked, portable project workflow definition.
3. **`<project_root>/devflow.local.yaml`** (alongside `devflow.yaml`): Gitignored local overrides for SSH hosts, usernames, key paths, local mount paths, and lab profiles.
4. **Environment variables (`DEVFLOW_*`)**: Runtime overrides in the process environment.
5. **CLI flags**: Per-invocation overrides (`--profile`, `--netns`, `--host-net`, `--suite`, `--output`, etc.).

Nested mappings are deep-merged across layers so `devflow.local.yaml` only needs to specify overridden fields (such as `build.options.host` or `build.options.user`).

## Tracked `devflow.yaml` vs. Gitignored `devflow.local.yaml`

Keep vendor-neutral, shareable workflow definitions in `devflow.yaml` and put machine-specific details in `devflow.local.yaml`:

```yaml
# devflow.local.yaml (gitignored)
build:
  options:
    host: "build.example.internal"
    port: 22
    user: "builder"
    key_path: "~/.ssh/id_ed25519"
    remote_source_dir: "/home/builder/workspace/firmware"
```

## Environment Variable Overrides

`ConfigLoader` parses `DEVFLOW_*` environment variables using `__` as the hierarchy delimiter:

| Pattern | Example | Target |
| :--- | :--- | :--- |
| `DEVFLOW_SCHEMA_VERSION` | `DEVFLOW_SCHEMA_VERSION=1` | `schema_version` (int) |
| `DEVFLOW_<SECTION>__<FIELD>` | `DEVFLOW_PROJECT__PROFILE=release` | `project.profile` |
| `DEVFLOW_WORKFLOW__REQUIRE_APPROVAL` | `DEVFLOW_WORKFLOW__REQUIRE_APPROVAL=analyze,plan` | `workflow.require_approval` (CSV or YAML list) |
| `DEVFLOW_<SECTION>__ENABLED` | `DEVFLOW_DEPLOY__ENABLED=true` | `<section>.enabled` (bool) |
| `DEVFLOW_<SECTION>__ADAPTER` | `DEVFLOW_VERIFY__ADAPTER=pytest` | `<section>.adapter` |
| `DEVFLOW_<SECTION>__OPTIONS__<KEY>` | `DEVFLOW_BUILD__OPTIONS__HOST=build.example.internal` | `<section>.options.<key>` |
| `DEVFLOW_VERIFY__SUITES__<SUITE>__ADAPTER` | `DEVFLOW_VERIFY__SUITES__API__ADAPTER=pytest` | `verify.suites.<suite>.adapter` |
| `DEVFLOW_VERIFY__SUITES__<SUITE>__ENABLED` | `DEVFLOW_VERIFY__SUITES__API__ENABLED=false` | `verify.suites.<suite>.enabled` |
| `DEVFLOW_VERIFY__SUITES__<SUITE>__OPTIONS__<KEY>` | `DEVFLOW_VERIFY__SUITES__API__OPTIONS__DEFAULT_NETNS=ns-lab` | `verify.suites.<suite>.options.<key>` |

## Core Top-Level Sections

- `schema_version`: Must be `1`.
- `project`: `name` (str), `profile` (str, default `"default"`), `description` (str).
- `workflow`: `state_dir` (str, default `".devflow"`), `require_approval` (list of stages from `analyze`, `plan`, `develop`, `test`, `report`; default `["analyze", "plan"]`).
- `source`, `build`, `deploy`, `report`: `adapter` (str), `enabled` (bool), `options` (mapping).
- `verify`: `adapter` (str), `enabled` (bool), `options` (mapping), `default_suite` (str), `suites` (mapping of `<suite_name>` -> `{adapter, enabled, options}`).

## Built-In Adapter Options

### `source`: `git`

- `repo_path` (str, default `"."`): Local git repository path (supports sibling paths like `"../firmware-repo"`).
- `prefer_remote` (bool, default `false`): When `true` (requires `remote_host` and `remote_repo_path`), `devflow status` and `devflow git` execute directly on the remote host via SSH instead of running `git` against the local `repo_path` (ideal when `repo_path` is a slow SMB/CIFS or NFS mount). Override per invocation with `devflow git --local -- ...` or `devflow git --remote -- ...`.
- `remote_host` (str, optional): Remote SSH host for workspace inspection and `devflow git`.
- `remote_port` (int, default `22`): Remote SSH port (`1..65535`).
- `remote_user` (str, optional): Remote SSH username.
- `remote_key_path` (str, optional): SSH identity file path.
- `remote_repo_path` (str, optional): Git repo path on remote host.
- `remote_log_glob` (str, optional): Remote log glob to detect latest build log (shell metacharacters rejected).

### `build`: `command`

- `cwd` (str, default `"."`): Working directory relative to `project_root`.
- `default_profile` (str, default `"default"`): Default `{profile}` value.
- `clean_cmd_template` (str, optional): Clean command supporting `{profile}`, `{env_flag}`, `{extra_args}`.
- `build_cmd_template` (str, required on build): Build command supporting `{profile}`, `{env_flag}`, `{extra_args}`.
- `env_map` (mapping `str -> str`, default `{}`): Maps `--env <key>` to `{env_flag}`.
- `artifact_template` (str, optional): Expected output path supporting `{profile}`.
- `triage_log_path` (str, optional): Local build log file parsed by `build --triage`.
- `triage_patterns` (list of regex strings, optional): Custom regex rules evaluated before built-in compiler rules.

### `build`: `remote_ssh`

- `host` (str, required), `port` (int, default `22`), `user` (str, required), `remote_source_dir` (str, required).
- `key_path` (str, optional): SSH identity file.
- `env_bootstrap` (str, optional): Shell snippet sourced before remote clean/build/triage (e.g., `"source ~/.build_env.sh"`).
- `extra_path` (str, optional): `PATH` prefix prepended on the remote host.
- `default_profile` (str, default `"default"`), `clean_cmd_template` (str), `build_cmd_template` (str), `env_map` (mapping `str -> str`).
- `triage_cmd` (str, optional): Remote command executed inside `remote_source_dir` for `build --triage`.
- `triage_patterns` (list of regex strings, optional): Custom triage regex rules.
- `fetch_mode` (`"local_mount"` | `"scp"`, default `"local_mount"`):
  - `"local_mount"`: Verifies `local_artifact_template` locally (e.g., over CIFS/NFS).
  - `"scp"`: Copies `remote_artifact_template` via `scp` into `local_artifact_dir` (or `local_artifact_template` fallback).
- `local_artifact_template`, `remote_artifact_template`, `local_artifact_dir` (str, optional).

### `deploy`: `noop`

- Accepts empty `options: {}` only; returns a no-op success without running any command.

### `deploy`: `command`

- `cwd` (str, default `"."`): Working directory.
- `cmd_template` (str, required on deploy): Command template supporting `{image}`, `{target}`, `{extra_args}`.
- `extra_args` (list or string, optional): Default extra arguments appended or substituted.

### `deploy`: `netlab_dut`

- `netlab_bin` (str, default `"netlab"`): `netlab` executable or path.
- `netlab_profile` (str, default `"physical"`): Passed as `netlab --profile <name>`.
- `netlab_work_dir` (str, optional): Passed as `netlab --work-dir <path>`.
- `default_netns` (str, default `""`): Default DUT namespace (e.g., `"ns-pc"`).
- `http_port` (int, default `8088`): Ephemeral HTTP staging server port.
- `reboot_timeout_s` (float, default `180.0`): Post-flash SSH recovery timeout in seconds.
- `allow_same_bank` (bool, default `false`): Allow success when active boot bank does not switch after reboot.
- `use_sudo` (`"auto"` | `"always"` | `"never"`, default `"auto"`): Non-interactive `sudo -n` elevation when `--netns` is active and non-root.

### `verify`: `command`

- `cwd` (str, default `"."`): Working directory.
- `cmd_template` (str): Default verification command supporting `{suite}`, `{scenario}`, `{extra_args}`, `{evidence_dir}`.
- `probe_cmd` (str, optional): Command run on `verify --probe`.
- `stats_cmd` (str, optional): Command run on `verify --stats`.

### `verify`: `pytest`

- `pytest_bin` (str, default `"pytest"`): Pytest binary (supports relative paths like `"../api-validator/.venv/bin/pytest"`).
- `cwd` (str, default `"."`): Target repository working directory.
- `test_root` (str, default `"tests"`): Base test directory for `--scenario` resolution.
- `default_args` (list of str, default `[]`): Always passed to pytest.
- `netns_arg` (str, default `""`): Flag template or name forwarded when `--netns` is active (e.g., `"--netns"` or `"--netns={netns}"`).
- `host_net_arg` (str, default `""`): Flag forwarded when `--host-net` is active (e.g., `"--no-netns"`).
- `default_netns` (str, default `""`): Default namespace when neither `--netns` nor `--host-net` is passed.
- `use_sudo` (`"auto"` | `"always"` | `"never"`, default `"never"`): Selective `sudo -n` when namespace is active.
- `junit_xml` (bool, default `true`): Automatically passes `--junitxml=<evidence_dir>/junit.xml` and parses counts/failures.
- `artifact_args` (list of str, default `[]`): Extra flags supporting `{evidence_dir}` placeholder (e.g., `["--html", "{evidence_dir}/api_report.html"]`).

### `verify`: `netlab`

- `netlab_bin` (str, default `"netlab"`), `pytest_bin` (str, default `"pytest"`).
- `netlab_profile` (str, default `"physical"`), `netlab_work_dir` (str, default `""`).
- `default_netns` (str, default `""`), `scenario_root` (str, default `"tests/scenarios"`).
- `use_sudo` (`"auto"` | `"always"` | `"never"`, default `"auto"`).
- `default_pytest_args` (list of str, default `[]`).

### Multi-Suite `verify.suites`

Configure multiple verification suites under `verify.suites.<name>` and set `verify.default_suite`:

```yaml
verify:
  default_suite: "netlab"
  suites:
    netlab:
      adapter: "netlab"
      enabled: true
      options:
        netlab_profile: "physical"
        netlab_work_dir: "../netlab"
        default_netns: "ns-pc"
        scenario_root: "../netlab/tests/scenarios"
    api:
      adapter: "pytest"
      enabled: true
      options:
        cwd: "../api-validator"
        pytest_bin: "../api-validator/.venv/bin/pytest"
        test_root: "tests/api"
        default_args: ["-m", "api", "--profile", "dut.local"]
        netns_arg: "--netns"
        host_net_arg: "--no-netns"
        default_netns: "ns-pc"
        use_sudo: "auto"
        junit_xml: true
        artifact_args: ["--html", "{evidence_dir}/api_report.html", "--self-contained-html"]
```

### `report`: `standard` (alias `markdown`)

- `formats` (list containing `"markdown"` and/or `"json"`, default `["markdown", "json"]`).
