"""Unit tests for 5-layer configuration models and loader."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from devflow.adapters import create_default_registry
from devflow.config.loader import load_devflow_config
from devflow.config.models import (
    AdapterSectionConfig,
    DevflowConfig,
    ProjectConfig,
    VerifyConfig,
    WorkflowConfig,
)
from devflow.domain.exceptions import ConfigError


def test_config_loader_defaults_when_yaml_absent(tmp_path: Path) -> None:
    cfg = load_devflow_config(tmp_path, env={})

    assert isinstance(cfg, DevflowConfig)
    assert isinstance(cfg.project, ProjectConfig)
    assert isinstance(cfg.workflow, WorkflowConfig)
    assert isinstance(cfg.source, AdapterSectionConfig)
    assert isinstance(cfg.build, AdapterSectionConfig)
    assert isinstance(cfg.deploy, AdapterSectionConfig)
    assert isinstance(cfg.verify, VerifyConfig)
    assert isinstance(cfg.report, AdapterSectionConfig)

    assert cfg.schema_version == 1
    assert cfg.project_root == tmp_path.resolve()
    assert cfg.workflow.state_dir == ".devflow"
    assert cfg.workflow.require_approval == ("analyze", "plan")
    assert cfg.source.adapter == "git"
    assert cfg.build.adapter == "command"
    assert cfg.verify.adapter == "command"
    assert cfg.report.adapter == "markdown"

    with pytest.raises(FrozenInstanceError):
        cfg.schema_version = 2  # type: ignore[misc]

    with pytest.raises(TypeError):
        cfg.build.options["injected"] = True  # type: ignore[index]


def test_config_loader_5_layer_precedence_and_options_env_override(tmp_path: Path) -> None:
    (tmp_path / "devflow.yaml").write_text(
        """
schema_version: 1
project:
  name: sample-service
  profile: lab-a
workflow:
  state_dir: .devflow-custom
  require_approval:
    - analyze
    - plan
build:
  adapter: command
  enabled: true
  options:
    host: yaml.example.internal
    user: ci-builder
    port: 22
    target: all
deploy:
  adapter: ssh
  enabled: false
  options:
    host: deploy-yaml.example.internal
    remote_dir: /opt/app
""".lstrip(),
        encoding="utf-8",
    )

    (tmp_path / "devflow.local.yaml").write_text(
        """
project:
  profile: lab-local
build:
  options:
    host: local.example.internal
    key_path: /home/user/.ssh/id_test
deploy:
  options:
    host: deploy-local.example.internal
""".lstrip(),
        encoding="utf-8",
    )

    env = {
        "DEVFLOW_BUILD__OPTIONS__HOST": "build.example.internal",
        "DEVFLOW_DEPLOY__ENABLED": "true",
    }
    cli_overrides = {
        "build": {
            "options": {
                "target": "cli-target",
            }
        }
    }

    cfg = load_devflow_config(tmp_path, env=env, cli_overrides=cli_overrides)

    assert cfg.project.name == "sample-service"
    assert cfg.project.profile == "lab-local"
    assert cfg.workflow.state_dir == ".devflow-custom"
    # Build options reflect deep-merge across yaml -> local.yaml -> env -> cli
    assert cfg.build.options["user"] == "ci-builder"
    assert cfg.build.options["port"] == 22
    assert cfg.build.options["key_path"] == "/home/user/.ssh/id_test"
    assert cfg.build.options["host"] == "build.example.internal"
    assert cfg.build.options["target"] == "cli-target"
    # Deploy reflects local.yaml deep merge + env boolean override
    assert cfg.deploy.enabled is True
    assert cfg.deploy.options["host"] == "deploy-local.example.internal"
    assert cfg.deploy.options["remote_dir"] == "/opt/app"

    # CLI override takes highest precedence over env var
    cfg_cli_wins = load_devflow_config(
        tmp_path,
        env=env,
        cli_overrides={"build": {"options": {"host": "cli.example.internal"}}},
    )
    assert cfg_cli_wins.build.options["host"] == "cli.example.internal"


def test_config_loader_rejects_unknown_top_level_and_section_keys(tmp_path: Path) -> None:
    # Unknown top-level section
    (tmp_path / "devflow.yaml").write_text("buld:\n  adapter: command\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})

    # Unknown fixed key inside a section
    (tmp_path / "devflow.yaml").write_text("build:\n  adaptor: command\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})

    # Unknown key in verify.suites.<name>
    (tmp_path / "devflow.yaml").write_text(
        """
verify:
  adapter: command
  suites:
    smoke:
      unknown_key: true
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})

    # Unknown default_suite when suites is non-empty
    (tmp_path / "devflow.yaml").write_text(
        """
verify:
  adapter: command
  default_suite: nonexistent
  suites:
    unit:
      enabled: true
      options:
        cmd: pytest -q
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})

    # Valid base yaml with nested custom options is preserved; invalid env/cli keys rejected
    (tmp_path / "devflow.yaml").write_text(
        """
build:
  adapter: command
  options:
    custom_nested:
      retries: 3
      flags: ["--fast"]
""".lstrip(),
        encoding="utf-8",
    )
    ok_cfg = load_devflow_config(tmp_path, env={})
    assert ok_cfg.build.options["custom_nested"]["retries"] == 3

    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={"DEVFLOW_UNKNOWN__FIELD": "1"})

    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={}, cli_overrides={"build": {"bad_key": 1}})


def test_config_loader_verify_suites_and_default_suite_resolution(tmp_path: Path) -> None:
    (tmp_path / "devflow.yaml").write_text(
        """
verify:
  adapter: command
  default_suite: unit
  suites:
    unit:
      enabled: true
      options:
        command: ["pytest", "tests/unit"]
    e2e:
      adapter: ssh
      enabled: false
      options:
        host: lab-node
        command: run-e2e
""".lstrip(),
        encoding="utf-8",
    )
    (tmp_path / "devflow.local.yaml").write_text(
        """
verify:
  suites:
    e2e:
      options:
        host: lab-node-local
""".lstrip(),
        encoding="utf-8",
    )

    cfg = load_devflow_config(tmp_path, env={})

    resolved_name, resolved_suite = cfg.verify.resolve_suite()
    assert resolved_name == "unit"
    assert resolved_suite.adapter == "command"
    assert resolved_suite.options["command"] == ["pytest", "tests/unit"]

    enabled = cfg.verify.enabled_suites()
    assert [name for name, _ in enabled] == ["unit"]

    e2e_name, e2e_suite = cfg.verify.resolve_suite("e2e")
    assert e2e_name == "e2e"
    assert e2e_suite.options["host"] == "lab-node-local"
    assert e2e_suite.options["command"] == "run-e2e"

    with pytest.raises(ConfigError):
        cfg.verify.resolve_suite("missing")


def test_config_loader_rejects_bad_explicit_path_yaml_schema_and_stages(tmp_path: Path) -> None:
    missing = tmp_path / "missing.yaml"
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, config_path=missing, env={})

    bad_yaml = tmp_path / "devflow.yaml"
    bad_yaml.write_text("project: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})

    bad_yaml.write_text("schema_version: 2\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})

    bad_yaml.write_text(
        "workflow:\n  require_approval:\n    - analyze\n    - deploy_typo\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_devflow_config(tmp_path, env={})


def test_env_option_overrides_coerce_non_string_adapter_options_while_keeping_yaml_strict(
    tmp_path: Path,
) -> None:
    (tmp_path / "devflow.yaml").write_text(
        """
schema_version: 1
build:
  adapter: remote_ssh
  enabled: true
  options:
    host: builder.example.invalid
    port: 22
    user: ci
    remote_source_dir: /opt/fw
    default_profile: default
    build_cmd_template: "make {profile}"
deploy:
  adapter: netlab_dut
  enabled: true
  options:
    netlab_profile: physical
    allow_same_bank: false
    reboot_timeout_s: 180.0
verify:
  adapter: pytest
  enabled: true
  default_suite: api
  suites:
    api:
      adapter: pytest
      enabled: true
      options:
        cwd: .
        test_root: tests
        default_args: ["-q"]
        junit_xml: true
report:
  adapter: standard
  enabled: true
  options:
    formats: ["markdown", "json"]
""".lstrip(),
        encoding="utf-8",
    )

    env = {
        "DEVFLOW_BUILD__OPTIONS__PORT": "2222",
        "DEVFLOW_BUILD__OPTIONS__DEFAULT_PROFILE": "1234",
        "DEVFLOW_BUILD__OPTIONS__ENV_MAP": '{"prod": "--release"}',
        "DEVFLOW_DEPLOY__OPTIONS__ALLOW_SAME_BANK": "true",
        "DEVFLOW_DEPLOY__OPTIONS__REBOOT_TIMEOUT_S": "45.5",
        "DEVFLOW_VERIFY__SUITES__API__OPTIONS__JUNIT_XML": "false",
        "DEVFLOW_VERIFY__SUITES__API__OPTIONS__DEFAULT_ARGS": '["-v","-s"]',
        "DEVFLOW_REPORT__OPTIONS__FORMATS": "json",
    }
    cfg = load_devflow_config(tmp_path, env=env)
    registry = create_default_registry()

    build_adapter = registry.resolve(
        "build", cfg.build.adapter, cfg.build.options, project_root=tmp_path
    )
    assert build_adapter.options.port == 2222
    assert isinstance(build_adapter.options.port, int)
    assert build_adapter.options.default_profile == "1234"
    assert type(build_adapter.options.default_profile) is str
    assert dict(build_adapter.options.env_map) == {"prod": "--release"}

    deploy_adapter = registry.resolve(
        "deploy", cfg.deploy.adapter, cfg.deploy.options, project_root=tmp_path
    )
    assert deploy_adapter.options.allow_same_bank is True
    assert deploy_adapter.options.reboot_timeout_s == 45.5

    api_suite = cfg.verify.suites["api"]
    verify_adapter = registry.resolve(
        "verify", api_suite.adapter, api_suite.options, project_root=tmp_path
    )
    assert verify_adapter.options.junit_xml is False
    assert verify_adapter.options.default_args == ("-v", "-s")

    report_renderer = registry.resolve(
        "report", cfg.report.adapter, cfg.report.options
    )
    assert report_renderer.options.formats == ("json",)

    # Numeric/boolean-looking string options from env still pass require_str cleanly.
    env_on = {**env, "DEVFLOW_BUILD__OPTIONS__DEFAULT_PROFILE": "on"}
    cfg_on = load_devflow_config(tmp_path, env=env_on)
    build_on = registry.resolve(
        "build", cfg_on.build.adapter, cfg_on.build.options, project_root=tmp_path
    )
    assert build_on.options.default_profile == "on"
    assert type(build_on.options.default_profile) is str

    # Invalid env option syntax raises ConfigError.
    with pytest.raises(ConfigError):
        bad_cfg = load_devflow_config(
            tmp_path, env={"DEVFLOW_BUILD__OPTIONS__PORT": "not-a-port"}
        )
        registry.resolve(
            "build", bad_cfg.build.adapter, bad_cfg.build.options, project_root=tmp_path
        )

    # Plain YAML string for port MUST still strictly raise ConfigError.
    (tmp_path / "devflow.yaml").write_text(
        """
schema_version: 1
build:
  adapter: remote_ssh
  enabled: true
  options:
    host: builder.example.invalid
    port: "2222"
    user: ci
    remote_source_dir: /opt/fw
""".lstrip(),
        encoding="utf-8",
    )
    yaml_str_port_cfg = load_devflow_config(tmp_path, env={})
    with pytest.raises(ConfigError, match="integer"):
        registry.resolve(
            "build",
            yaml_str_port_cfg.build.adapter,
            yaml_str_port_cfg.build.options,
            project_root=tmp_path,
        )
