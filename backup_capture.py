#!/usr/bin/env python3
"""
Consistent bounded-pause backup capture and restore verification for data/ and projects/.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Condition
from typing import Iterator, List, Optional

import yaml

from state_manager import ProjectStateManager

DEFAULT_DATA_DIR = Path("data")
DEFAULT_PROJECTS_DIR = Path("projects")
DEFAULT_SNAPSHOTS_DIR = Path("data/snapshots")
DEFAULT_DRAIN_TIMEOUT_SECONDS = 30.0
MAX_DRAIN_TIMEOUT_SECONDS = 120.0


class BackupBusyError(RuntimeError):
    """Raised when another backup capture is already in progress."""


class BackupTimeoutError(TimeoutError):
    """Raised when in-flight writes do not drain before the capture timeout."""


class WritePauseGate:
    """Coordinates mutating operations with bounded-pause snapshot captures."""

    def __init__(self) -> None:
        self._cond = Condition()
        self._active_writes = 0
        self._pausing = False

    @property
    def is_paused(self) -> bool:
        with self._cond:
            return self._pausing

    def try_enter_write(self) -> bool:
        """Non-blocking write admission for HTTP handlers; returns False while paused."""
        with self._cond:
            if self._pausing:
                return False
            self._active_writes += 1
            return True

    def enter_write(self) -> None:
        """Blocking write admission for background scheduler jobs."""
        with self._cond:
            while self._pausing:
                self._cond.wait()
            self._active_writes += 1

    def leave_write(self) -> None:
        with self._cond:
            if self._active_writes > 0:
                self._active_writes -= 1
            if self._active_writes == 0:
                self._cond.notify_all()

    @contextmanager
    def write_operation(self) -> Iterator[None]:
        self.enter_write()
        try:
            yield
        finally:
            self.leave_write()

    @contextmanager
    def paused(self, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS) -> Iterator[None]:
        """Stop admitting new writes, drain in-flight writes, and always resume on exit."""
        if drain_timeout <= 0:
            raise ValueError("drain_timeout must be positive")
        with self._cond:
            if self._pausing:
                raise BackupBusyError("Another backup capture is already in progress")
            self._pausing = True
            deadline = time.monotonic() + drain_timeout
            try:
                while self._active_writes > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BackupTimeoutError(
                            f"Timed out after {drain_timeout:.1f}s waiting for "
                            f"{self._active_writes} in-flight write(s) to finish"
                        )
                    self._cond.wait(timeout=remaining)
            except BaseException:
                self._pausing = False
                self._cond.notify_all()
                raise
        try:
            yield
        finally:
            with self._cond:
                self._pausing = False
                self._cond.notify_all()


_backup_gate = WritePauseGate()


def get_backup_gate() -> WritePauseGate:
    return _backup_gate


@dataclass
class SnapshotResult:
    snapshot: str
    path: str
    created_at: str
    data_files: int
    project_files: int


def _count_files(root: Path) -> int:
    return sum(1 for item in root.rglob("*") if item.is_file())


def capture_snapshot(
    data_dir: Path = DEFAULT_DATA_DIR,
    projects_dir: Path = DEFAULT_PROJECTS_DIR,
    snapshots_dir: Optional[Path] = None,
    gate: Optional[WritePauseGate] = None,
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
) -> SnapshotResult:
    """Capture an atomic, point-in-time snapshot of data/ and projects/."""
    active_gate = gate or _backup_gate
    target_snapshots_dir = snapshots_dir or Path(
        os.environ.get("PROJECT_BOT_SNAPSHOTS_DIR", str(data_dir / "snapshots"))
    )
    target_snapshots_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    snapshot_name = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    staging_dir = target_snapshots_dir / f".staging-{snapshot_name}"
    final_dir = target_snapshots_dir / snapshot_name

    resolved_snapshots = target_snapshots_dir.resolve()

    def _ignore_snapshots(current_dir: str, names: List[str]) -> List[str]:
        ignored: List[str] = []
        base = Path(current_dir).resolve()
        for name in names:
            if (base / name) == resolved_snapshots:
                ignored.append(name)
        return ignored

    published = False
    try:
        with active_gate.paused(drain_timeout=drain_timeout):
            for stale in target_snapshots_dir.glob(".staging-*"):
                shutil.rmtree(stale, ignore_errors=True)
            staging_dir.mkdir(parents=True, exist_ok=False)
            staged_data = staging_dir / "data"
            staged_projects = staging_dir / "projects"

            if data_dir.exists():
                shutil.copytree(data_dir, staged_data, ignore=_ignore_snapshots)
            else:
                staged_data.mkdir(parents=True, exist_ok=True)

            if projects_dir.exists():
                shutil.copytree(projects_dir, staged_projects)
            else:
                staged_projects.mkdir(parents=True, exist_ok=True)

            data_files = _count_files(staged_data)
            project_files = _count_files(staged_projects)
            manifest = {
                "snapshot": snapshot_name,
                "created_at": now.isoformat(),
                "data_files": data_files,
                "project_files": project_files,
            }
            (staging_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2),
                encoding="utf-8",
            )
            os.replace(staging_dir, final_dir)
            published = True
    finally:
        if not published and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    return SnapshotResult(
        snapshot=snapshot_name,
        path=str(final_dir),
        created_at=now.isoformat(),
        data_files=data_files,
        project_files=project_files,
    )


@dataclass
class BackupVerificationResult:
    valid: bool
    json_files_checked: int
    project_files_checked: int
    errors: List[str]


def _validate_markdown_project(md_path: Path, state_manager: ProjectStateManager) -> Optional[str]:
    try:
        text = md_path.read_text(encoding="utf-8")
    except Exception as exc:
        return f"{md_path.name}: failed to read UTF-8 ({exc})"

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return f"{md_path.name}: missing YAML frontmatter delimiter"
    closing_idx = next(
        (idx for idx in range(1, len(lines)) if lines[idx].strip() == "---"),
        None,
    )
    if closing_idx is None:
        return f"{md_path.name}: unclosed YAML frontmatter"
    frontmatter_raw = "\n".join(lines[1:closing_idx])
    try:
        parsed = yaml.safe_load(frontmatter_raw)
    except yaml.YAMLError as exc:
        return f"{md_path.name}: invalid YAML frontmatter ({exc})"
    if not isinstance(parsed, dict) or not parsed:
        return f"{md_path.name}: YAML frontmatter must be a non-empty mapping"

    try:
        record, _ = state_manager.read_project_record(str(md_path))
    except Exception as exc:
        return f"{md_path.name}: ProjectStateManager failed to parse ({exc})"
    if record is None:
        return f"{md_path.name}: failed to parse into ProjectRecord"
    return None


def _validate_schedules_payload(payload: object) -> List[str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("schedules"), list):
        return ["schedules.json: expected object with 'schedules' list"]
    from scheduler_manager import CommandStep, ExecutionResult, Schedule

    errors: List[str] = []
    for idx, item in enumerate(payload["schedules"]):
        if not isinstance(item, dict):
            errors.append(f"schedules.json[{idx}]: entry must be an object")
            continue
        try:
            entry = dict(item)
            entry["execution_history"] = [
                ExecutionResult(**h) for h in entry.get("execution_history", [])
            ]
            entry["cli_commands"] = [
                CommandStep(**c) for c in entry.get("cli_commands", [])
            ]
            schedule = Schedule(**entry)
            if not isinstance(schedule.id, str) or not schedule.id or not isinstance(schedule.name, str):
                errors.append(f"schedules.json[{idx}]: invalid 'id' or 'name'")
        except Exception as exc:
            errors.append(f"schedules.json[{idx}]: invalid schedule entry ({exc})")
    return errors


def verify_backup(backup_dir: Path) -> BackupVerificationResult:
    """Validate restored data/ JSON files and projects/ Markdown & ledger files."""
    errors: List[str] = []
    json_checked = 0
    projects_checked = 0

    data_dir = backup_dir / "data"
    projects_dir = backup_dir / "projects"

    if not data_dir.is_dir():
        errors.append(f"Missing data directory: {data_dir}")
    if not projects_dir.is_dir():
        errors.append(f"Missing projects directory: {projects_dir}")
    if errors:
        return BackupVerificationResult(False, 0, 0, errors)

    if not (data_dir / "schedules.json").is_file():
        errors.append("Missing required state file: data/schedules.json")

    for json_path in sorted(data_dir.glob("*.json")):
        json_checked += 1
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{json_path.name}: invalid JSON ({exc})")
            continue

        if json_path.name == "schedules.json":
            errors.extend(_validate_schedules_payload(payload))
        elif json_path.name == "notified_projects.json":
            if not isinstance(payload, dict) or not isinstance(payload.get("notified_ids"), list):
                errors.append("notified_projects.json: expected object with 'notified_ids' list")
            elif not all(isinstance(item, str) for item in payload["notified_ids"]):
                errors.append("notified_projects.json: 'notified_ids' entries must be strings")

    for json_path in sorted(projects_dir.rglob("*.json")):
        json_checked += 1
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"projects/{json_path.name}: invalid JSON ({exc})")
            continue
        if json_path.name == "rss_seen_ledger.json":
            if not isinstance(payload, dict) or not isinstance(payload.get("entries"), dict):
                errors.append("projects/rss_seen_ledger.json: expected object with 'entries' mapping")

    state_manager = ProjectStateManager(str(projects_dir))
    for md_path in sorted(projects_dir.rglob("*.md")):
        projects_checked += 1
        error = _validate_markdown_project(md_path, state_manager)
        if error:
            errors.append(error)

    return BackupVerificationResult(
        valid=len(errors) == 0,
        json_files_checked=json_checked,
        project_files_checked=projects_checked,
        errors=errors,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Project Bot backup verification helper")
    subparsers = parser.add_subparsers(dest="command", required=True)

    verify_parser = subparsers.add_parser("verify", help="Verify a restored backup directory")
    verify_parser.add_argument("backup_dir", type=Path, help="Path containing data/ and projects/")

    args = parser.parse_args(argv)
    if args.command == "verify":
        result = verify_backup(args.backup_dir)
        output = json.dumps(asdict(result), indent=2)
        if result.valid:
            print(output)
            return 0
        print(output, file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
