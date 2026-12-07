import json
from dataclasses import asdict

import pytest
import yaml

import scheduler_manager
from scheduler_manager import CommandStep, ExecutionResult, Schedule, SchedulerManager


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    schedules_path = tmp_path / "schedules.json"
    monkeypatch.setattr(scheduler_manager, "SCHEDULES_FILE", schedules_path)
    monkeypatch.delenv("PROJECT_BOT_MANAGED_SCHEDULES_FILE", raising=False)
    for key in ("ID", "NAME", "DESCRIPTION", "ENABLED", "CRON", "TIME_ZONE"):
        monkeypatch.delenv(f"PROJECT_BOT_RSS_SCHEDULE_{key}", raising=False)
    return tmp_path, schedules_path


def start_manager():
    manager = object.__new__(SchedulerManager)
    manager.__init__()
    return manager


def test_managed_schedules_reconciles_create_update_prune_and_preserves_history(isolated_env, monkeypatch):
    tmp_path, schedules_path = isolated_env
    existing = Schedule(
        id="projekt-feeds",
        name="Old Name",
        description="Old Description",
        enabled=False,
        workflow_type="cli_sequence",
        cli_commands=[CommandStep("python main.py --rss-ingest", "Old step")],
        cron_schedule="0 * * * *",
        timezone="UTC",
        created_at="2026-11-26T22:00:00",
        last_run="2026-12-07T10:00:00",
        last_status="success",
        execution_history=[ExecutionResult("run-1", "2026-12-07T10:00:00", status="success")],
    )
    stale = Schedule(id="stale-ui-schedule", name="Stale", description="", enabled=True, workflow_type="cli_sequence")
    schedules_path.write_text(json.dumps({"schedules": [asdict(existing), asdict(stale)]}))

    managed_file = tmp_path / "managed-schedules.yaml"
    managed_file.write_text(
        yaml.safe_dump(
            [
                {
                    "id": "projekt-feeds",
                    "name": "Projekt-Feeds (Lokal)",
                    "description": "Scrapes Freelancermap & virtual7",
                    "enabled": True,
                    "cron": "*/15 * * * *",
                    "timeZone": "Europe/Berlin",
                    "commands": [
                        {
                            "name": "RSS Scrape",
                            "command": "python main.py --rss-ingest --no-applications --no-purge",
                            "timeout": 600,
                        },
                        {
                            "name": "Notify",
                            "command": "python notify_accepted.py",
                            "timeout": 120,
                            "continueOnError": True,
                        },
                    ],
                },
                {
                    "id": "nightly-check",
                    "name": "Nightly Check",
                    "enabled": False,
                    "cron": "0 3 * * *",
                    "commands": [{"name": "Dry run", "command": "python main.py --rss-ingest --dry-run"}],
                },
            ]
        )
    )
    monkeypatch.setenv("PROJECT_BOT_MANAGED_SCHEDULES_FILE", str(managed_file))

    manager = start_manager()
    assert set(manager.schedules.keys()) == {"projekt-feeds", "nightly-check"}
    assert {job.id for job in manager.scheduler.get_jobs()} == {"job_projekt-feeds"}

    feeds = manager.get_schedule("projekt-feeds")
    assert feeds.name == "Projekt-Feeds (Lokal)"
    assert feeds.description == "Scrapes Freelancermap & virtual7"
    assert feeds.cron_schedule == "*/15 * * * *"
    assert feeds.timezone == "Europe/Berlin"
    assert feeds.created_at == "2026-11-26T22:00:00"
    assert feeds.last_run == "2026-12-07T10:00:00"
    assert feeds.last_status == "success"
    assert [r.run_id for r in feeds.execution_history] == ["run-1"]
    assert [s.command for s in feeds.cli_commands] == [
        "python main.py --rss-ingest --no-applications --no-purge",
        "python notify_accepted.py",
    ]
    assert feeds.cli_commands[1].continue_on_error is True

    # Persisted schedules.json also pruned the stale entry
    persisted_ids = {s["id"] for s in json.loads(schedules_path.read_text())["schedules"]}
    assert persisted_ids == {"projekt-feeds", "nightly-check"}


def test_managed_schedules_blocks_all_http_mutations(isolated_env, monkeypatch):
    import server_enhanced

    tmp_path, _ = isolated_env
    managed_file = tmp_path / "managed-schedules.yaml"
    managed_file.write_text(
        yaml.safe_dump(
            [
                {
                    "id": "projekt-feeds",
                    "name": "Projekt-Feeds (Lokal)",
                    "enabled": True,
                    "cron": "*/15 * * * *",
                    "commands": [{"name": "RSS", "command": "python main.py --rss-ingest --no-applications --no-purge"}],
                }
            ]
        )
    )
    monkeypatch.setenv("PROJECT_BOT_MANAGED_SCHEDULES_FILE", str(managed_file))

    manager = start_manager()
    monkeypatch.setattr(server_enhanced, "scheduler_manager", manager)
    manager.scheduler.start(paused=True)
    try:
        client = server_enhanced.app.test_client()
        base = "/api/v1/schedules"

        listed = {item["id"]: item for item in client.get(base).get_json()}
        assert listed["projekt-feeds"]["managed"] is True

        assert client.put(f"{base}/projekt-feeds", json={"cron_schedule": "0 * * * *"}).status_code == 409
        assert client.post(f"{base}/projekt-feeds/toggle").status_code == 409
        assert client.delete(f"{base}/projekt-feeds").status_code == 409
        create_resp = client.post(
            base,
            json={
                "name": "UI Created",
                "description": "",
                "workflow_type": "cli_sequence",
                "cli_commands": [{"name": "Step", "command": "python main.py --rss-ingest"}],
                "cron_schedule": "0 * * * *",
            },
        )
        assert create_resp.status_code == 409
    finally:
        manager.stop()


def test_managed_schedules_and_rss_id_mutually_exclusive(isolated_env, monkeypatch):
    tmp_path, _ = isolated_env
    managed_file = tmp_path / "managed-schedules.yaml"
    managed_file.write_text("[]\n")
    monkeypatch.setenv("PROJECT_BOT_MANAGED_SCHEDULES_FILE", str(managed_file))
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "legacy-rss")
    with pytest.raises(ValueError, match="Cannot set both"):
        start_manager()


@pytest.mark.parametrize(
    "payload",
    [
        [{"name": "Missing id", "cron": "*/15 * * * *", "commands": [{"name": "A", "command": "python main.py"}]}],
        [
            {"id": "dup", "name": "A", "cron": "*/15 * * * *", "commands": [{"name": "A", "command": "python main.py"}]},
            {"id": "dup", "name": "B", "cron": "*/15 * * * *", "commands": [{"name": "B", "command": "python main.py"}]},
        ],
        [{"id": "bad-cron", "name": "A", "cron": "not-a-cron", "commands": [{"name": "A", "command": "python main.py"}]}],
        [{"id": "no-cmds", "name": "A", "cron": "*/15 * * * *", "commands": []}],
    ],
)
def test_invalid_managed_schedules_fails_fast_without_touching_pvc(isolated_env, monkeypatch, payload):
    tmp_path, schedules_path = isolated_env
    schedules_path.write_text('{"schedules": []}')
    before = schedules_path.read_bytes()

    managed_file = tmp_path / "managed-schedules.yaml"
    managed_file.write_text(yaml.safe_dump(payload))
    monkeypatch.setenv("PROJECT_BOT_MANAGED_SCHEDULES_FILE", str(managed_file))

    with pytest.raises(ValueError):
        start_manager()
    assert schedules_path.read_bytes() == before
