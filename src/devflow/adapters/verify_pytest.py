"""Generic pytest verification adapter supporting local and external netns test repos."""

from __future__ import annotations

import os
import re
import shlex
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.adapters.build_command import (
    coerce_extra_args_tokens,
    render_placeholders,
    resolve_project_path,
    select_build_runner,
)
from devflow.adapters.deploy_netlab_dut import (
    resolve_executable_bin,
    resolve_netns_selection,
    select_sudo_runner,
)
from devflow.adapters.registry import (
    ensure_options_mapping,
    reject_unknown_keys,
    require_bool,
    require_choice,
    require_str,
    require_str_tuple,
)
from devflow.domain.exceptions import CommandError, ConfigError, ExecutionError
from devflow.domain.models import VerifyResult
from devflow.infra.runner import LocalRunner
from devflow.ports.runner import CommandRunner

_VALID_SUDO_MODES: frozenset[str] = frozenset({"auto", "always", "never"})
_ALLOWED_PYTEST_VERIFY_OPTIONS: frozenset[str] = frozenset(
    {
        "pytest_bin",
        "cwd",
        "test_root",
        "default_args",
        "netns_arg",
        "host_net_arg",
        "default_netns",
        "use_sudo",
        "junit_xml",
        "artifact_args",
    }
)

_PYTEST_COUNT_RE = re.compile(
    r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)\b"
)


def resolve_scenario_target(
    search_root: Path,
    scenario: str,
    *,
    extra_bases: Sequence[Path] = (),
) -> tuple[str, tuple[str, ...]]:
    """Resolve scenario/test name: exact path -> root/<name> -> root/test_<name>.py -> -k <name>."""
    cleaned = scenario.strip()
    if not cleaned:
        return (str(search_root), ())
    if "\x00" in cleaned:
        raise ConfigError(f"Invalid scenario name containing NUL byte: {scenario!r}")

    cand = Path(cleaned)
    if cand.is_absolute() and cand.exists():
        return (str(cand), ())
    for base in extra_bases:
        rel_cand = base / cand
        if rel_cand.exists():
            return (str(rel_cand.resolve()), ())

    direct = search_root / cand
    if direct.exists():
        return (str(direct.resolve()), ())

    py_filename = f"test_{cleaned}" if cleaned.endswith(".py") else f"test_{cleaned}.py"
    prefixed = search_root / py_filename
    if prefixed.is_file():
        return (str(prefixed.resolve()), ())

    return (str(search_root), ("-k", cleaned))


def _extract_junitxml_path(args: Sequence[str], *, work_dir: Path) -> Path | None:
    for idx, arg in enumerate(args):
        if arg.startswith("--junitxml="):
            raw = arg.split("=", 1)[1].strip()
            return resolve_project_path(work_dir, raw) if raw else None
        if arg == "--junitxml" and idx + 1 < len(args):
            raw = args[idx + 1].strip()
            return resolve_project_path(work_dir, raw) if raw else None
    return None


def parse_junit_xml_report(
    xml_path: Path,
) -> tuple[int, int, int, tuple[str, ...], float]:
    """Parse JUnit XML file into ``(total, failed, skipped, failures, duration_s)``."""
    try:
        root = ET.parse(xml_path).getroot()
    except (ET.ParseError, OSError) as exc:
        raise ExecutionError(f"Failed to parse JUnit XML '{xml_path}': {exc}") from exc

    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = list(root.findall("testsuite"))
    else:
        suites = list(root.findall(".//testsuite"))

    total = 0
    failed = 0
    skipped = 0
    duration_s = 0.0
    failures: list[str] = []

    for suite in suites:
        total += int(suite.attrib.get("tests", 0))
        failed += int(suite.attrib.get("failures", 0))
        failed += int(suite.attrib.get("errors", 0))
        skipped += int(suite.attrib.get("skipped", 0))
        raw_time = suite.attrib.get("time")
        if raw_time is not None:
            try:
                duration_s += float(raw_time)
            except ValueError:
                pass

        for testcase in suite.findall("testcase"):
            classname = testcase.attrib.get("classname", "")
            name = testcase.attrib.get("name", "<unknown>")
            label = f"{classname}::{name}" if classname else name
            for tag in ("failure", "error"):
                node = testcase.find(tag)
                if node is not None:
                    msg = (node.attrib.get("message") or node.text or tag).strip()
                    failures.append(f"{label}: {msg}")

    return (total, failed, skipped, tuple(failures), duration_s)


def parse_pytest_stdout_counts(stdout: str) -> tuple[int, int, int] | None:
    """Best-effort parse of pytest summary line counts ``(total, failed, skipped)``."""
    counts: dict[str, int] = {}
    for num_str, label in _PYTEST_COUNT_RE.findall(stdout):
        key = "error" if label == "errors" else label
        counts[key] = counts.get(key, 0) + int(num_str)
    if not counts:
        return None
    passed_n = counts.get("passed", 0) + counts.get("xpassed", 0)
    failed_n = counts.get("failed", 0) + counts.get("error", 0) + counts.get("xfailed", 0)
    skipped_n = counts.get("skipped", 0)
    total_n = passed_n + failed_n + skipped_n
    return (total_n, failed_n, skipped_n)


def render_artifact_args(
    artifact_args: Sequence[str],
    *,
    evidence_dir: Path | None,
) -> tuple[str, ...]:
    """Substitute ``{evidence_dir}`` inside each pre-tokenized artifact argument."""
    rendered: list[str] = []
    for item in artifact_args:
        if "{evidence_dir}" in item and evidence_dir is None:
            raise ConfigError(
                f"artifact_args entry '{item}' references '{{evidence_dir}}', "
                "but no evidence_dir was provided."
            )
        rendered.append(
            render_placeholders(
                item,
                {"evidence_dir": str(evidence_dir) if evidence_dir is not None else ""},
            )
        )
    return tuple(rendered)


@dataclass(frozen=True)
class PytestVerifyOptions:
    """Validated options for ``PytestVerifyAdapter``."""

    pytest_bin: str = "pytest"
    cwd: str = "."
    test_root: str = "tests"
    default_args: tuple[str, ...] = ()
    netns_arg: str = ""
    host_net_arg: str = ""
    default_netns: str = ""
    use_sudo: str = "never"
    junit_xml: bool = True
    artifact_args: tuple[str, ...] = ()


class PytestVerifyAdapter:
    """``VerifyAdapter`` executing pytest suites in local or external repositories."""

    name: str = "pytest"

    def __init__(
        self,
        options: Mapping[str, Any] | PytestVerifyOptions | None = None,
        *,
        runner: CommandRunner | None = None,
        project_root: Path | None = None,
        euid_fn: Callable[[], int] | None = None,
    ) -> None:
        if isinstance(options, PytestVerifyOptions):
            self.options = options
        elif options is not None:
            self.options = self.validate_options(options)
        else:
            self.options = PytestVerifyOptions()

        self.runner: CommandRunner = runner if runner is not None else LocalRunner()
        self._project_root = Path(project_root) if project_root is not None else Path(".")
        self._euid_fn: Callable[[], int] = (
            euid_fn if euid_fn is not None else (lambda: os.geteuid())
        )

    @staticmethod
    def validate_options(raw_options: Mapping[str, Any]) -> PytestVerifyOptions:
        """Strictly validate ``verify.pytest`` options into ``PytestVerifyOptions``."""
        data = ensure_options_mapping(raw_options, context="verify.pytest.options")
        reject_unknown_keys(
            data, _ALLOWED_PYTEST_VERIFY_OPTIONS, context="verify.pytest.options"
        )

        pytest_bin = require_str(
            data.get("pytest_bin", "pytest"),
            field="verify.pytest.options.pytest_bin",
            allow_empty=False,
        )
        cwd = require_str(
            data.get("cwd", "."),
            field="verify.pytest.options.cwd",
            allow_empty=False,
        )
        test_root = require_str(
            data.get("test_root", "tests"),
            field="verify.pytest.options.test_root",
            allow_empty=False,
        )
        default_args = require_str_tuple(
            data.get("default_args", ()),
            field="verify.pytest.options.default_args",
        )
        netns_arg = require_str(
            data.get("netns_arg", ""),
            field="verify.pytest.options.netns_arg",
            allow_empty=True,
        )
        host_net_arg = require_str(
            data.get("host_net_arg", ""),
            field="verify.pytest.options.host_net_arg",
            allow_empty=True,
        )
        default_netns = require_str(
            data.get("default_netns", ""),
            field="verify.pytest.options.default_netns",
            allow_empty=True,
            allow_whitespace=False,
        )
        use_sudo = require_choice(
            data.get("use_sudo", "never"),
            _VALID_SUDO_MODES,
            field="verify.pytest.options.use_sudo",
        )
        junit_xml = require_bool(
            data.get("junit_xml", True),
            field="verify.pytest.options.junit_xml",
        )
        artifact_args = require_str_tuple(
            data.get("artifact_args", ()),
            field="verify.pytest.options.artifact_args",
        )

        return PytestVerifyOptions(
            pytest_bin=pytest_bin,
            cwd=cwd,
            test_root=test_root,
            default_args=default_args,
            netns_arg=netns_arg,
            host_net_arg=host_net_arg,
            default_netns=default_netns,
            use_sudo=use_sudo,
            junit_xml=junit_xml,
            artifact_args=artifact_args,
        )

    def _resolve_options(
        self, options: Mapping[str, Any] | PytestVerifyOptions | None
    ) -> PytestVerifyOptions:
        if options is None:
            return self.options
        if isinstance(options, PytestVerifyOptions):
            return options
        return self.validate_options(options)

    def _build_netns_args(
        self,
        opts: PytestVerifyOptions,
        *,
        effective_netns: str,
        netns: str | None,
        host_net: bool,
    ) -> tuple[str, ...]:
        explicit_host = host_net or (netns is not None and not netns.strip())
        if explicit_host:
            if opts.host_net_arg.strip():
                return tuple(shlex.split(opts.host_net_arg.strip()))
            return ()
        if effective_netns and opts.netns_arg.strip():
            flag = opts.netns_arg.strip()
            if "{netns}" in flag:
                rendered = render_placeholders(flag, {"netns": effective_netns})
                return tuple(shlex.split(rendered))
            return tuple(shlex.split(flag)) + (effective_netns,)
        return ()

    def verify(
        self,
        project_root: Path | None = None,
        options: Mapping[str, Any] | None = None,
        *,
        suite: str = "",
        dry_run: bool = False,
        scenario: str = "",
        netns: str | None = None,
        host_net: bool = False,
        extra_args: Sequence[str] | str | None = None,
        evidence_dir: Path | None = None,
    ) -> VerifyResult:
        """Execute pytest in ``cwd`` and parse JUnit XML counts into ``VerifyResult``."""
        root = Path(project_root) if project_root is not None else self._project_root
        opts = self._resolve_options(options)
        work_dir = resolve_project_path(root, opts.cwd)
        base_test_root = resolve_project_path(work_dir, opts.test_root)

        target, k_args = resolve_scenario_target(
            base_test_root,
            scenario,
            extra_bases=(work_dir, root),
        )
        effective_netns, _ = resolve_netns_selection(
            opts.default_netns,
            netns=netns,
            host_net=host_net,
        )

        active_runner, is_dry = select_build_runner(self.runner, dry_run=dry_run)
        exec_runner = select_sudo_runner(
            active_runner,
            use_sudo=opts.use_sudo,
            requires_root=bool(effective_netns) and not is_dry,
            euid_fn=self._euid_fn,
        )

        extra_tokens = coerce_extra_args_tokens(extra_args)
        pytest_exe = resolve_executable_bin(
            root,
            opts.pytest_bin,
            fallback_dir=work_dir,
        )
        argv: list[str] = [pytest_exe, target]
        argv.extend(k_args)
        argv.extend(opts.default_args)
        argv.extend(
            self._build_netns_args(
                opts,
                effective_netns=effective_netns,
                netns=netns,
                host_net=host_net,
            )
        )

        junit_path: Path | None = None
        if opts.junit_xml and evidence_dir is not None and not is_dry:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            all_existing = opts.default_args + extra_tokens
            explicit_junit = _extract_junitxml_path(all_existing, work_dir=work_dir)
            if explicit_junit is not None:
                junit_path = explicit_junit
            else:
                junit_path = evidence_dir / "junit.xml"
                argv.append(f"--junitxml={junit_path}")
        elif evidence_dir is not None and opts.artifact_args and not is_dry:
            evidence_dir.mkdir(parents=True, exist_ok=True)

        effective_ev_dir = (
            evidence_dir
            if evidence_dir is not None
            else (Path("<evidence_dir>") if is_dry else None)
        )
        argv.extend(render_artifact_args(opts.artifact_args, evidence_dir=effective_ev_dir))
        argv.extend(extra_tokens)

        effective_suite = suite.strip() or "pytest"
        returncode = 0
        stdout = ""
        stderr = ""
        duration_s = 0.0
        try:
            res = exec_runner.run(argv, cwd=work_dir, check=True)
            stdout = res.stdout
            stderr = res.stderr
            duration_s = res.duration_s
        except CommandError as exc:
            returncode = exc.returncode
            stdout = exc.stdout
            stderr = exc.stderr

        if is_dry:
            return VerifyResult(
                suite=effective_suite,
                passed=True,
                total=0,
                failed=0,
                skipped=0,
                duration_seconds=duration_s,
                summary=f"Dry-run pytest for suite '{effective_suite}'",
                report_path=None,
                failures=(),
            )

        if junit_path is not None and junit_path.is_file():
            total, failed, skipped, failures, xml_dur = parse_junit_xml_report(junit_path)
            passed_cnt = max(0, total - failed - skipped)
            passed = (returncode == 0) and (failed == 0)
            if not passed and not failures:
                detail = stderr.strip() or stdout.strip() or f"pytest exited with code {returncode}"
                failures = (detail,)
            effective_dur = duration_s if duration_s > 0.0 else xml_dur
            return VerifyResult(
                suite=effective_suite,
                passed=passed,
                total=total,
                failed=failed,
                skipped=skipped,
                duration_seconds=effective_dur,
                summary=(
                    f"pytest {passed_cnt} passed, {failed} failed, "
                    f"{skipped} skipped (total={total})"
                ),
                report_path=str(junit_path),
                failures=failures,
            )

        parsed_counts = parse_pytest_stdout_counts(stdout)
        passed = returncode == 0
        if parsed_counts is not None:
            total, failed, skipped = parsed_counts
        else:
            total = 0 if passed else 1
            failed = 0 if passed else 1
            skipped = 0

        failures_tuple: tuple[str, ...] = ()
        if not passed:
            detail = stderr.strip() or stdout.strip() or f"pytest exited with code {returncode}"
            failures_tuple = (detail,)

        report_path = str(evidence_dir) if (evidence_dir is not None and evidence_dir.exists()) else None
        return VerifyResult(
            suite=effective_suite,
            passed=passed,
            total=total,
            failed=failed,
            skipped=skipped,
            duration_seconds=duration_s,
            summary=(
                f"pytest suite '{effective_suite}' "
                f"{'passed' if passed else f'failed (exit {returncode})'}"
            ),
            report_path=report_path,
            failures=failures_tuple,
        )


__all__ = [
    "PytestVerifyAdapter",
    "PytestVerifyOptions",
    "parse_junit_xml_report",
    "parse_pytest_stdout_counts",
    "render_artifact_args",
    "resolve_scenario_target",
]
