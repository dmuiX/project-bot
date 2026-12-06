import json
import shutil
import threading
from pathlib import Path

import pytest

from backup_capture import (
    BackupTimeoutError,
    WritePauseGate,
    capture_snapshot,
    main as backup_cli_main,
    verify_backup,
)


def _valid_schedule_entry():
    return {
        "id": "rss-1",
        "name": "RSS Scan",
        "description": "Local RSS scan",
        "enabled": True,
        "workflow_type": "cli_sequence",
        "cli_commands": [{"command": "python main.py --rss-ingest", "name": "RSS"}],
    }


def _seed_workspace(tmp_path: Path):
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    data_dir.mkdir()
    projects_dir.mkdir()

    (data_dir / "schedules.json").write_text(
        json.dumps({"schedules": [_valid_schedule_entry()]}),
        encoding="utf-8",
    )
    (data_dir / "notified_projects.json").write_text(
        json.dumps({"notified_ids": ["proj-1", "deleted-proj-99"]}),
        encoding="utf-8",
    )
    (projects_dir / "rss_seen_ledger.json").write_text(
        json.dumps({"version": 1, "entries": {"proj-1": {"decision": "captured"}}}),
        encoding="utf-8",
    )
    (projects_dir / "proj-1.md").write_text(
        "---\nproject_id: proj-1\ntitle: DevOps Engineer\nstate: accepted\n---\n\n# DevOps Engineer\n",
        encoding="utf-8",
    )
    return data_dir, projects_dir


def test_concurrent_multi_file_mutations_never_produce_mixed_era_snapshot(tmp_path):
    data_dir, projects_dir = _seed_workspace(tmp_path)
    gate = WritePauseGate()
    stop_event = threading.Event()
    errors = []

    def mutator():
        gen = 0
        while not stop_event.is_set():
            gen += 1
            with gate.write_operation():
                (data_dir / "notified_projects.json").write_text(
                    json.dumps({"notified_ids": [f"gen-{gen}"]}),
                    encoding="utf-8",
                )
                (projects_dir / "proj-1.md").write_text(
                    f"---\nproject_id: gen-{gen}\ntitle: Gen {gen}\nstate: accepted\n---\n\n# Gen {gen}\n",
                    encoding="utf-8",
                )

    worker = threading.Thread(target=mutator, daemon=True)
    worker.start()
    try:
        for _ in range(10):
            snap = capture_snapshot(data_dir=data_dir, projects_dir=projects_dir, gate=gate)
            snap_dir = Path(snap.path)
            notified = json.loads((snap_dir / "data" / "notified_projects.json").read_text(encoding="utf-8"))
            md_text = (snap_dir / "projects" / "proj-1.md").read_text(encoding="utf-8")
            if notified["notified_ids"] != ["proj-1", "deleted-proj-99"]:
                expected_id = notified["notified_ids"][0]
                assert f"project_id: {expected_id}" in md_text
            assert not (snap_dir / "data" / "snapshots").exists()
    except Exception as exc:
        errors.append(exc)
    finally:
        stop_event.set()
        worker.join(timeout=5)
    assert not errors
    assert not gate.is_paused


def test_timeout_failed_capture_and_stale_staging_cleanup(tmp_path, monkeypatch):
    data_dir, projects_dir = _seed_workspace(tmp_path)
    snapshots_dir = data_dir / "snapshots"
    gate = WritePauseGate()

    # 1. Timeout while an in-flight write is held
    assert gate.try_enter_write()
    try:
        with pytest.raises(BackupTimeoutError):
            capture_snapshot(
                data_dir=data_dir,
                projects_dir=projects_dir,
                snapshots_dir=snapshots_dir,
                gate=gate,
                drain_timeout=0.05,
            )
    finally:
        gate.leave_write()

    assert not gate.is_paused
    assert list(snapshots_dir.iterdir()) == []

    # 2. Mid-copy failure discards staging dir and resumes writes
    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copytree", boom)
    with pytest.raises(OSError, match="disk full"):
        capture_snapshot(
            data_dir=data_dir,
            projects_dir=projects_dir,
            snapshots_dir=snapshots_dir,
            gate=gate,
        )
    assert not gate.is_paused
    assert list(snapshots_dir.iterdir()) == []

    # 3. Orphaned .staging-* from a prior SIGKILL is swept on next capture
    monkeypatch.undo()
    orphan = snapshots_dir / ".staging-orphan-123"
    orphan.mkdir(parents=True)
    (orphan / "partial.txt").write_text("leftover", encoding="utf-8")
    snap = capture_snapshot(data_dir=data_dir, projects_dir=projects_dir, snapshots_dir=snapshots_dir, gate=gate)
    assert not orphan.exists()
    assert Path(snap.path).is_dir()


def test_http_endpoint_validation_and_write_pause(tmp_path, monkeypatch):
    import server_enhanced

    data_dir, projects_dir = _seed_workspace(tmp_path)
    snapshots_dir = data_dir / "snapshots"
    gate = WritePauseGate()
    monkeypatch.setattr(server_enhanced, "get_backup_gate", lambda: gate)
    monkeypatch.setattr(
        server_enhanced,
        "capture_snapshot",
        lambda drain_timeout=30.0: capture_snapshot(
            data_dir=data_dir,
            projects_dir=projects_dir,
            snapshots_dir=snapshots_dir,
            gate=gate,
            drain_timeout=drain_timeout,
        ),
    )

    client = server_enhanced.app.test_client()
    assert client.post("/api/v1/backup/capture", json=["not-a-dict"]).status_code == 400
    assert client.post("/api/v1/backup/capture", json={"drain_timeout": True}).status_code == 400

    resp = client.post("/api/v1/backup/capture", json={"drain_timeout": 5})
    assert resp.status_code == 201
    payload = resp.get_json()
    assert Path(payload["path"]).is_dir()
    assert payload["data_files"] == 2
    assert payload["project_files"] == 2

    # In-flight write causes 503 on drain timeout and leaves gate unpaused
    assert gate.try_enter_write()
    try:
        assert client.post("/api/v1/backup/capture", json={"drain_timeout": 0.1}).status_code == 503
    finally:
        gate.leave_write()
    assert not gate.is_paused

    # While paused, mutating API requests return 503 and concurrent capture returns 409
    with gate.paused(drain_timeout=1.0):
        assert client.post("/api/v1/schedules", json={}).status_code == 503
        assert client.post("/api/v1/backup/capture", json={}).status_code == 409


def test_restore_verification_passes_valid_and_fails_closed_on_corruption(tmp_path, monkeypatch):
    data_dir, projects_dir = _seed_workspace(tmp_path)
    snap = capture_snapshot(data_dir=data_dir, projects_dir=projects_dir)
    snap_dir = Path(snap.path)

    # Run from a separate CWD to ensure verify_backup never creates ./projects in CWD
    other_cwd = tmp_path / "empty_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    valid_res = verify_backup(snap_dir)
    assert valid_res.valid is True
    assert valid_res.json_files_checked == 3
    assert valid_res.project_files_checked == 1
    assert not (other_cwd / "projects").exists()
    assert backup_cli_main(["verify", str(snap_dir)]) == 0

    # Corrupt schedules.json fails closed
    (snap_dir / "data" / "schedules.json").write_text("{broken json", encoding="utf-8")
    assert verify_backup(snap_dir).valid is False
    assert backup_cli_main(["verify", str(snap_dir)]) == 1

    # Invalid schedule schema (missing required fields) fails closed
    (snap_dir / "data" / "schedules.json").write_text(json.dumps({"schedules": [{"id": "x"}]}), encoding="utf-8")
    assert verify_backup(snap_dir).valid is False

    # Restore schedules.json, then corrupt projects/rss_seen_ledger.json
    (snap_dir / "data" / "schedules.json").write_text(
        json.dumps({"schedules": [_valid_schedule_entry()]}), encoding="utf-8"
    )
    (snap_dir / "projects" / "rss_seen_ledger.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    assert verify_backup(snap_dir).valid is False
    (snap_dir / "projects" / "rss_seen_ledger.json").write_text(
        json.dumps({"version": 1, "entries": {}}), encoding="utf-8"
    )

    # Missing/empty frontmatter fails closed
    (snap_dir / "projects" / "proj-1.md").write_text("# No frontmatter\n", encoding="utf-8")
    assert verify_backup(snap_dir).valid is False

    # Broken YAML frontmatter fails closed
    (snap_dir / "projects" / "proj-1.md").write_text("---\ntitle: [unclosed\n---\n# Broken\n", encoding="utf-8")
    bad_md = verify_backup(snap_dir)
    assert bad_md.valid is False
    assert any("invalid YAML frontmatter" in err for err in bad_md.errors)
