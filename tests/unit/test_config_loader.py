"""Unit tests for 5-layer configuration models and loader."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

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
