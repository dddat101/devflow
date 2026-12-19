"""Append-only workflow event log, git fingerprinting, and effectiveness metrics."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from devflow.domain.models import WorkItemState

_SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format (seconds precision)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class GitFingerprint:
    """Lightweight snapshot of a repository's HEAD commit and working tree dirtiness."""

    is_repo: bool = False
    head: str = ""
    branch: str = ""
    dirty: bool = False
    changed_files: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_repo": self.is_repo,
            "head": self.head,
            "branch": self.branch,
            "dirty": self.dirty,
            "changed_files": self.changed_files,
        }


def probe_git_fingerprint(
    repo_path: Path | str | None,
    *,
    ignore_dir: str = ".devflow",
) -> GitFingerprint:
    """Probe HEAD SHA, branch, and dirty state without raising if git/repo is absent.

    Excludes ``ignore_dir`` (default ``.devflow``) so devflow's own state files never
    trigger false-positive dirty/drift warnings when not yet gitignored.
    """
    if repo_path is None:
        return GitFingerprint()
    target = Path(repo_path)
    if not target.is_dir():
        return GitFingerprint()

    try:
        head_proc = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if head_proc.returncode != 0:
            # Could be an initialized git repo with no commits yet; check work-tree
            wt_proc = subprocess.run(
                ["git", "-C", str(target), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if wt_proc.returncode != 0:
                return GitFingerprint()
            head = ""
        else:
            head = head_proc.stdout.strip()

        branch_proc = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""

        status_cmd = ["git", "-C", str(target), "status", "--porcelain"]
        if ignore_dir:
            status_cmd.extend(["--", ".", f":(exclude){ignore_dir}"])
        status_proc = subprocess.run(
            status_cmd,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        changed = (
            sum(1 for line in status_proc.stdout.splitlines() if line.strip())
            if status_proc.returncode == 0
            else 0
        )
        return GitFingerprint(
            is_repo=True,
            head=head,
            branch=branch,
            dirty=changed > 0,
            changed_files=changed,
        )
    except (OSError, subprocess.SubprocessError):
        return GitFingerprint()


def append_event(path: Path | str, event: Mapping[str, Any]) -> Path:
    """Append a single schema-versioned JSON line to ``events.jsonl``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "ts": str(event.get("ts") or utc_now_iso()),
        **{k: v for k, v in event.items() if k not in {"schema_version", "ts"}},
    }
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    return target


def read_events(path: Path | str) -> list[dict[str, Any]]:
    """Read valid JSONL event records from ``path`` (returns empty list if missing)."""
    target = Path(path)
    if not target.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _execution_stats(events: Sequence[Mapping[str, Any]], command_name: str) -> dict[str, Any]:
    matching = [
        e
        for e in events
        if e.get("command") == command_name and not bool(e.get("dry_run", False))
    ]
    if not matching:
        return {
            "runs": 0,
            "passed": 0,
            "failed": 0,
            "first_pass": None,
            "attempts_to_first_pass": None,
            "retries": 0,
            "avg_duration_ms": 0.0,
        }

    passed = sum(1 for e in matching if int(e.get("exit_code", 1)) == 0)
    failed = len(matching) - passed
    first_pass = int(matching[0].get("exit_code", 1)) == 0
    attempts_to_first_pass: int | None = None
    for idx, e in enumerate(matching, start=1):
        if int(e.get("exit_code", 1)) == 0:
            attempts_to_first_pass = idx
            break
    durations = [float(e.get("duration_ms", 0.0) or 0.0) for e in matching]
    avg_ms = sum(durations) / len(durations) if durations else 0.0
    return {
        "runs": len(matching),
        "passed": passed,
        "failed": failed,
        "first_pass": first_pass,
        "attempts_to_first_pass": attempts_to_first_pass,
        "retries": max(0, (attempts_to_first_pass or len(matching)) - 1),
        "avg_duration_ms": round(avg_ms, 1),
    }


def _compute_stage_timings(events: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    stage_events: dict[str, list[tuple[datetime, str]]] = {}
    for e in events:
        stage = str(e.get("stage") or "").strip()
        if not stage:
            cmd = str(e.get("command") or "")
            if cmd == "build":
                stage = "develop"
            elif cmd in {"deploy", "verify"}:
                stage = "test"
            elif cmd == "report generate":
                stage = "report"
        if not stage:
            continue
        dt = _parse_iso(str(e.get("ts") or ""))
        if dt is None:
            continue
        stage_events.setdefault(stage, []).append((dt, str(e.get("ts"))))

    timings: dict[str, dict[str, Any]] = {}
    for stage, items in stage_events.items():
        items.sort(key=lambda pair: pair[0])
        first_dt, first_ts = items[0]
        last_dt, last_ts = items[-1]
        timings[stage] = {
            "events": len(items),
            "first_ts": first_ts,
            "last_ts": last_ts,
            "span_seconds": round(max(0.0, (last_dt - first_dt).total_seconds()), 1),
        }
    return timings


def compute_drift(
    events: Sequence[Mapping[str, Any]],
    current_git: GitFingerprint | None = None,
) -> dict[str, Any]:
    """Check whether repository code drifted since the last passing verify event."""
    last_verify: Mapping[str, Any] | None = None
    for e in reversed(events):
        if (
            e.get("command") in {"verify", "pipeline"}
            and not bool(e.get("dry_run", False))
            and int(e.get("exit_code", 1)) == 0
        ):
            last_verify = e
            break

    last_head = str(last_verify.get("git_head") or "") if last_verify else ""
    last_dirty = last_verify.get("git_dirty") if last_verify else None
    cur_head = current_git.head if current_git else ""
    cur_dirty = current_git.dirty if current_git else None
    cur_is_repo = current_git.is_repo if current_git else False

    reasons: list[str] = []
    if last_verify is None:
        if cur_is_repo:
            reasons.append("no passing verify event recorded in events.jsonl")
    elif cur_is_repo:
        if last_head and cur_head and last_head != cur_head:
            reasons.append(
                f"git HEAD moved since last passing verify ({last_head} -> {cur_head})"
            )
        if last_dirty is True:
            reasons.append(
                f"last passing verify ran on a dirty working tree (head={last_head or 'unknown'})"
            )
        if cur_dirty is True:
            reasons.append(
                f"working tree has {current_git.changed_files if current_git else 'uncommitted'} uncommitted change(s)"
            )

    drifted = bool(reasons) and cur_is_repo and (
        (last_verify is not None) and (
            (last_head and cur_head and last_head != cur_head)
            or cur_dirty is True
            or last_dirty is True
        )
    )
    return {
        "drifted": drifted,
        "reasons": reasons,
        "last_verify_ts": str(last_verify.get("ts") or "") if last_verify else "",
        "last_verify_git_head": last_head,
        "last_verify_git_dirty": last_dirty,
        "current_git_head": cur_head,
        "current_git_dirty": cur_dirty,
    }


def compute_metrics(
    events: Sequence[Mapping[str, Any]],
    *,
    run_id: str | None = None,
    state: WorkItemState | None = None,
    current_git: GitFingerprint | None = None,
) -> dict[str, Any]:
    """Compute workflow effectiveness and execution metrics from ``events.jsonl``."""
    command_counts: Counter[str] = Counter()
    exit_code_counts: Counter[str] = Counter()
    actor_counts: Counter[str] = Counter()
    durations: list[float] = []
    gate_blocks = 0
    rejections = 0
    force_events = 0
    stale_transitions = 0

    for e in events:
        cmd = str(e.get("command") or "unknown")
        command_counts[cmd] += 1
        code = int(e.get("exit_code", 0))
        exit_code_counts[str(code)] += 1
        actor = str(e.get("actor") or "unknown")
        actor_counts[actor] += 1
        durations.append(float(e.get("duration_ms", 0.0) or 0.0))
        if code == 3:
            gate_blocks += 1
        if cmd == "stage reject" and code == 0:
            rejections += 1
        if bool(e.get("forced", False)):
            force_events += 1
        if int(e.get("stale_count", 0) or 0) > 0:
            stale_transitions += int(e.get("stale_count", 0) or 0)

    duplicate_approvals: dict[str, int] = {}
    override_count = force_events
    if state is not None:
        override_count = len(state.overrides)
        for stage, rec in state.stages.items():
            if len(rec.approvals) > 1:
                duplicate_approvals[stage.value] = len(rec.approvals)

    total_ms = round(sum(durations), 1)
    avg_ms = round(total_ms / len(durations), 1) if durations else 0.0

    # Overall span from first to last recorded event
    parsed_times = [dt for e in events if (dt := _parse_iso(str(e.get("ts") or ""))) is not None]
    span_seconds = (
        round((max(parsed_times) - min(parsed_times)).total_seconds(), 1)
        if len(parsed_times) >= 2
        else 0.0
    )

    return {
        "schema_version": _SCHEMA_VERSION,
        "run_id": run_id or (state.work_id if state else None),
        "total_events": len(events),
        "span_seconds": span_seconds,
        "total_duration_ms": total_ms,
        "avg_duration_ms": avg_ms,
        "command_counts": dict(command_counts.most_common()),
        "exit_code_counts": dict(sorted(exit_code_counts.items())),
        "actor_counts": dict(actor_counts.most_common()),
        "gate_blocks": gate_blocks,
        "rejections": rejections,
        "overrides": override_count,
        "stale_transitions": stale_transitions,
        "duplicate_approvals": duplicate_approvals,
        "build": _execution_stats(events, "build"),
        "verify": _execution_stats(events, "verify"),
        "stage_timings": _compute_stage_timings(events),
        "drift": compute_drift(events, current_git=current_git),
    }


__all__ = [
    "GitFingerprint",
    "append_event",
    "compute_drift",
    "compute_metrics",
    "probe_git_fingerprint",
    "read_events",
    "utc_now_iso",
]
