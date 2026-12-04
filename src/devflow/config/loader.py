"""5-layer configuration loader with strict schema validation."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from devflow.config.models import (
    AdapterSectionConfig,
    DevflowConfig,
    ProjectConfig,
    VerifyConfig,
    WorkflowConfig,
)
from devflow.domain.exceptions import ConfigError
from devflow.domain.models import EnvOptionValue
from devflow.domain.stages import Stage

_SCHEMA_VERSION = 1
_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "project",
        "workflow",
        "source",
        "build",
        "deploy",
        "verify",
        "report",
    }
)
_PROJECT_KEYS: frozenset[str] = frozenset({"name", "profile", "description"})
_WORKFLOW_KEYS: frozenset[str] = frozenset({"state_dir", "require_approval"})
_ADAPTER_KEYS: frozenset[str] = frozenset({"adapter", "enabled", "options"})
_VERIFY_KEYS: frozenset[str] = frozenset(
    {"adapter", "enabled", "options", "default_suite", "suites"}
)
_ADAPTER_SECTIONS: frozenset[str] = frozenset({"source", "build", "deploy", "report"})
_VALID_STAGES: frozenset[str] = frozenset(stage.value for stage in Stage)


def _default_config_dict() -> dict[str, Any]:
    return {
        "schema_version": _SCHEMA_VERSION,
        "project": {
            "name": "",
            "profile": "default",
            "description": "",
        },
        "workflow": {
            "state_dir": ".devflow",
            "require_approval": ["analyze", "plan"],
        },
        "source": {"adapter": "git", "enabled": True, "options": {}},
        "build": {"adapter": "command", "enabled": True, "options": {}},
        "deploy": {"adapter": "noop", "enabled": False, "options": {}},
        "verify": {
            "adapter": "command",
            "enabled": True,
            "options": {},
            "default_suite": "",
            "suites": {},
        },
        "report": {"adapter": "markdown", "enabled": True, "options": {}},
    }


def _ensure_mapping(value: Any, *, context: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"Expected mapping for {context}, got {type(value).__name__}")
    return dict(value)


def _validate_keys(data: Mapping[str, Any], allowed: frozenset[str], *, context: str) -> None:
    unknown = sorted(str(k) for k in data.keys() if k not in allowed)
    if unknown:
        raise ConfigError(f"Unknown key(s) in {context}: {', '.join(unknown)}")


def _validate_adapter_layer(section: str, raw: Any) -> dict[str, Any]:
    data = _ensure_mapping(raw, context=f"section '{section}'")
    _validate_keys(data, _ADAPTER_KEYS, context=f"section '{section}'")
    if "options" in data:
        data["options"] = _ensure_mapping(data["options"], context=f"'{section}.options'")
    return data


def _validate_layer(raw: Any, *, source_label: str) -> dict[str, Any]:
    top = _ensure_mapping(raw, context=source_label)
    _validate_keys(top, _TOP_LEVEL_KEYS, context=source_label)
    validated: dict[str, Any] = {}

    if "schema_version" in top:
        validated["schema_version"] = top["schema_version"]

    if "project" in top:
        proj = _ensure_mapping(top["project"], context="section 'project'")
        _validate_keys(proj, _PROJECT_KEYS, context="section 'project'")
        validated["project"] = proj

    if "workflow" in top:
        wf = _ensure_mapping(top["workflow"], context="section 'workflow'")
        _validate_keys(wf, _WORKFLOW_KEYS, context="section 'workflow'")
        validated["workflow"] = wf

    for sec in _ADAPTER_SECTIONS:
        if sec in top:
            validated[sec] = _validate_adapter_layer(sec, top[sec])

    if "verify" in top:
        ver = _ensure_mapping(top["verify"], context="section 'verify'")
        _validate_keys(ver, _VERIFY_KEYS, context="section 'verify'")
        if "options" in ver:
            ver["options"] = _ensure_mapping(ver["options"], context="'verify.options'")
        if "suites" in ver:
            raw_suites = _ensure_mapping(ver["suites"], context="'verify.suites'")
            suites_clean: dict[str, Any] = {}
            for suite_name, suite_raw in raw_suites.items():
                if not isinstance(suite_name, str) or not suite_name.strip():
                    raise ConfigError("Verify suite name must be a non-empty string.")
                suites_clean[suite_name] = _validate_adapter_layer(
                    f"verify.suites.{suite_name}", suite_raw
                )
            ver["suites"] = suites_clean
        validated["verify"] = ver

    return validated


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _load_yaml_file(path: Path) -> dict[str, Any]:
    try:
        content = path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(content)
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Failed to load YAML config '{path}': {exc}") from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, Mapping):
        raise ConfigError(f"Top-level YAML in '{path}' must be a mapping.")
    return dict(parsed)


def _parse_bool_env(raw: str, *, key: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value for environment variable '{key}': {raw!r}")


def _parse_list_env(raw: str) -> list[str]:
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = yaml.safe_load(stripped)
        except yaml.YAMLError as exc:
            raise ConfigError(f"Invalid list syntax in environment variable: {raw!r}") from exc
        if not isinstance(parsed, list):
            raise ConfigError(f"Expected list in environment variable: {raw!r}")
        return [str(item) for item in parsed]
    return [item.strip() for item in stripped.split(",") if item.strip()]


def _set_nested_option(target: dict[str, Any], path_parts: Sequence[str], value: Any) -> None:
    cursor = target
    for part in path_parts[:-1]:
        existing = cursor.get(part)
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    cursor[path_parts[-1]] = value


def _env_to_override_dict(env: Mapping[str, str]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    prefix = "DEVFLOW_"

    for key, value in sorted(env.items()):
        if not key.startswith(prefix):
            continue
        rest = key[len(prefix) :]
        if rest == "SCHEMA_VERSION":
            try:
                overrides["schema_version"] = int(value)
            except ValueError as exc:
                raise ConfigError(f"Invalid integer for '{key}': {value!r}") from exc
            continue

        if "__" not in rest:
            continue

        parts = rest.split("__")
        if any(not part for part in parts):
            raise ConfigError(f"Malformed environment override key: '{key}'")

        section = parts[0].lower()
        if section not in (_TOP_LEVEL_KEYS - {"schema_version"}):
            raise ConfigError(f"Unknown config section in '{key}': '{section}'")

        if len(parts) == 2:
            field_name = parts[1].lower()
            if section == "project" and field_name in _PROJECT_KEYS:
                overrides.setdefault("project", {})[field_name] = value
            elif section == "workflow" and field_name in _WORKFLOW_KEYS:
                wf = overrides.setdefault("workflow", {})
                if field_name == "require_approval":
                    wf[field_name] = _parse_list_env(value)
                else:
                    wf[field_name] = value
            elif section in _ADAPTER_SECTIONS and field_name in {"adapter", "enabled"}:
                sec = overrides.setdefault(section, {})
                sec[field_name] = (
                    _parse_bool_env(value, key=key) if field_name == "enabled" else value
                )
            elif section == "verify" and field_name in {"adapter", "enabled", "default_suite"}:
                ver = overrides.setdefault("verify", {})
                ver[field_name] = (
                    _parse_bool_env(value, key=key) if field_name == "enabled" else value
                )
            else:
                raise ConfigError(f"Unknown config field in '{key}': '{section}.{field_name}'")
            continue

        if parts[1].lower() == "options":
            if section not in (_ADAPTER_SECTIONS | {"verify"}):
                raise ConfigError(f"Section '{section}' does not support options in '{key}'")
            option_path = [part.lower() for part in parts[2:]]
            sec_options = overrides.setdefault(section, {}).setdefault("options", {})
            _set_nested_option(sec_options, option_path, EnvOptionValue(value))
            continue

        if section == "verify" and parts[1].lower() == "suites" and len(parts) >= 4:
            suite_name = parts[2].lower()
            suite_dict = (
                overrides.setdefault("verify", {})
                .setdefault("suites", {})
                .setdefault(suite_name, {})
            )
            sub = parts[3].lower()
            if len(parts) == 4 and sub in {"adapter", "enabled"}:
                suite_dict[sub] = (
                    _parse_bool_env(value, key=key) if sub == "enabled" else value
                )
            elif len(parts) >= 5 and sub == "options":
                option_path = [part.lower() for part in parts[4:]]
                suite_opts = suite_dict.setdefault("options", {})
                _set_nested_option(suite_opts, option_path, EnvOptionValue(value))
            else:
                raise ConfigError(f"Invalid verify suite override key: '{key}'")
            continue

        raise ConfigError(f"Invalid configuration override key: '{key}'")

    return overrides


def _require_str(value: Any, *, field: str, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"Expected string for '{field}', got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise ConfigError(f"'{field}' must be a non-empty string")
    return value


def _require_bool(value: Any, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"Expected boolean for '{field}', got {type(value).__name__}")
    return value


def _build_adapter_config(raw: Mapping[str, Any], *, section: str) -> AdapterSectionConfig:
    adapter = _require_str(raw.get("adapter"), field=f"{section}.adapter", allow_empty=False)
    enabled = _require_bool(raw.get("enabled", True), field=f"{section}.enabled")
    options = _ensure_mapping(raw.get("options", {}), context=f"{section}.options")
    return AdapterSectionConfig(adapter=adapter, enabled=enabled, options=options)


def _materialize_config(merged: Mapping[str, Any], *, project_root: Path) -> DevflowConfig:
    schema_version = merged.get("schema_version", _SCHEMA_VERSION)
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise ConfigError(
            f"Expected integer 'schema_version', got {type(schema_version).__name__}"
        )
    if schema_version != _SCHEMA_VERSION:
        raise ConfigError(f"Unsupported config schema_version: {schema_version!r}")

    raw_proj = merged["project"]
    project = ProjectConfig(
        name=_require_str(raw_proj.get("name", ""), field="project.name"),
        profile=_require_str(raw_proj.get("profile", "default"), field="project.profile"),
        description=_require_str(raw_proj.get("description", ""), field="project.description"),
    )

    raw_wf = merged["workflow"]
    state_dir = _require_str(
        raw_wf.get("state_dir", ".devflow"), field="workflow.state_dir", allow_empty=False
    )
    raw_approvals = raw_wf.get("require_approval", ())
    if isinstance(raw_approvals, (str, bytes)) or not isinstance(raw_approvals, Sequence):
        raise ConfigError("Expected list of stage names for 'workflow.require_approval'")
    approvals: list[str] = []
    for item in raw_approvals:
        stage_name = _require_str(item, field="workflow.require_approval[]", allow_empty=False)
        if stage_name not in _VALID_STAGES:
            raise ConfigError(
                f"Invalid stage '{stage_name}' in 'workflow.require_approval'; "
                f"expected one of {sorted(_VALID_STAGES)}"
            )
        approvals.append(stage_name)
    workflow = WorkflowConfig(state_dir=state_dir, require_approval=tuple(approvals))

    source = _build_adapter_config(merged["source"], section="source")
    build = _build_adapter_config(merged["build"], section="build")
    deploy = _build_adapter_config(merged["deploy"], section="deploy")
    report = _build_adapter_config(merged["report"], section="report")

    raw_ver = merged["verify"]
    ver_adapter = _require_str(raw_ver.get("adapter", "command"), field="verify.adapter", allow_empty=False)
    ver_enabled = _require_bool(raw_ver.get("enabled", True), field="verify.enabled")
    ver_options = _ensure_mapping(raw_ver.get("options", {}), context="verify.options")
    default_suite = _require_str(raw_ver.get("default_suite", ""), field="verify.default_suite")

    raw_suites = _ensure_mapping(raw_ver.get("suites", {}), context="verify.suites")
    suites: dict[str, AdapterSectionConfig] = {}
    for suite_name, suite_raw in raw_suites.items():
        suite_map = _ensure_mapping(suite_raw, context=f"verify.suites.{suite_name}")
        if "adapter" not in suite_map:
            suite_map["adapter"] = ver_adapter
        suites[suite_name] = _build_adapter_config(
            suite_map, section=f"verify.suites.{suite_name}"
        )

    if default_suite and default_suite not in suites:
        raise ConfigError(
            f"Unknown verify.default_suite '{default_suite}'; "
            f"defined suites: {sorted(suites)}"
        )

    verify = VerifyConfig(
        adapter=ver_adapter,
        enabled=ver_enabled,
        options=ver_options,
        default_suite=default_suite,
        suites=suites,
    )

    return DevflowConfig(
        schema_version=schema_version,
        project_root=project_root.resolve(),
        project=project,
        workflow=workflow,
        source=source,
        build=build,
        deploy=deploy,
        verify=verify,
        report=report,
    )


def load_devflow_config(
    project_root: Path,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> DevflowConfig:
    """Load configuration with 5-layer precedence and strict key validation."""
    resolved_root = Path(project_root).resolve()
    merged = _default_config_dict()

    if config_path is not None:
        cfg_file = Path(config_path)
        if not cfg_file.is_file():
            raise ConfigError(f"Config file not found: {cfg_file}")
        layer2 = _validate_layer(_load_yaml_file(cfg_file), source_label=str(cfg_file))
        merged = _deep_merge(merged, layer2)
        local_file = cfg_file.parent / "devflow.local.yaml"
    else:
        cfg_file = resolved_root / "devflow.yaml"
        if cfg_file.is_file():
            layer2 = _validate_layer(_load_yaml_file(cfg_file), source_label=str(cfg_file))
            merged = _deep_merge(merged, layer2)
        local_file = resolved_root / "devflow.local.yaml"

    if local_file.is_file():
        layer3 = _validate_layer(_load_yaml_file(local_file), source_label=str(local_file))
        merged = _deep_merge(merged, layer3)

    env_map = os.environ if env is None else env
    layer4 = _validate_layer(_env_to_override_dict(env_map), source_label="environment")
    merged = _deep_merge(merged, layer4)

    if cli_overrides is not None:
        layer5 = _validate_layer(cli_overrides, source_label="cli_overrides")
        merged = _deep_merge(merged, layer5)

    return _materialize_config(merged, project_root=resolved_root)


__all__ = ["load_devflow_config"]
