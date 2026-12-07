import json
from dataclasses import asdict
from datetime import datetime
from threading import Event

import pytest

import scheduler_manager
from scheduler_manager import CommandStep, ExecutionResult, Schedule, SchedulerManager


@pytest.fixture
def schedules_file(tmp_path, monkeypatch):
    path = tmp_path / "schedules.json"
    monkeypatch.setattr(scheduler_manager, "SCHEDULES_FILE", path)
    for prefix in ("PROJECT_BOT_RSS_SCHEDULE", "PROJECT_BOT_EMAIL_SCHEDULE"):
        for key in ("ID", "ENABLED", "CRON", "TIME_ZONE"):
            monkeypatch.delenv(f"{prefix}_{key}", raising=False)
    return path


def start_manager():
    # Isolated manager instance to simulate restarts without sharing the singleton.
    manager = object.__new__(SchedulerManager)
    manager.__init__()
    return manager


def seed_schedules(path):
    managed = Schedule(
        id="existing-rss",
        name="Freelancermap RSS",
        description="Previous weekday schedule",
        enabled=True,
        workflow_type="cli_sequence",
        cli_commands=[
            CommandStep("python main.py --rss-ingest --no-applications --no-purge", "Existing RSS step"),
            CommandStep("python notify_accepted.py", "Existing digest step"),
        ],
        cron_schedule="*/15 7-23 * * mon-fri",
        timezone="Europe/Berlin",
        last_status="success",
        execution_history=[ExecutionResult("first-run", "2026-12-04T23:45:00", status="success")],
    )
    custom = Schedule("custom", "Custom schedule", "", True, "cli_sequence")
    path.write_text(json.dumps({"schedules": [asdict(managed), asdict(custom)]}))


def test_managed_schedule_overrides_existing_and_preserves_history(schedules_file, monkeypatch):
    seed_schedules(schedules_file)
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "true")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_CRON", "*/15 * * * *")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_TIME_ZONE", "UTC")

    manager = start_manager()
    schedule = manager.get_schedule("existing-rss")
    assert {job.id for job in manager.scheduler.get_jobs()} == {"job_existing-rss", "job_custom"}
    assert schedule.cron_schedule == "*/15 * * * *"
    assert schedule.timezone == "UTC"
    assert schedule.last_status == "success"
    assert schedule.execution_history[0].run_id == "first-run"
    assert [step.name for step in schedule.cli_commands] == ["Existing RSS step", "Existing digest step"]

    trigger = manager.scheduler.get_job("job_existing-rss").trigger
    saturday = datetime.fromisoformat("2026-12-05T23:59:00+00:00")
    assert trigger.get_next_fire_time(None, saturday).isoformat() == "2026-12-06T00:00:00+00:00"
    manager._save_schedules()

    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "false")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_CRON", "0 * * * *")
    restarted = start_manager()
    assert [job.id for job in restarted.scheduler.get_jobs()] == ["job_custom"]
    assert not restarted.get_schedule("existing-rss").enabled
    assert restarted.get_schedule("existing-rss").cron_schedule == "0 * * * *"

    monkeypatch.delenv("PROJECT_BOT_RSS_SCHEDULE_ID")
    unmanaged = start_manager()
    assert not unmanaged.is_managed_schedule("existing-rss")
    assert unmanaged.get_schedule("existing-rss").execution_history[0].run_id == "first-run"


def test_managed_schedule_creates_default_on_fresh_deployment(schedules_file, monkeypatch):
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "new-rss")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "true")

    manager = start_manager()
    assert [job.id for job in manager.scheduler.get_jobs()] == ["job_new-rss"]
    schedule = manager.get_schedule("new-rss")
    assert schedule.cron_schedule == "*/15 * * * *"
    assert [step.command for step in schedule.cli_commands] == [
        "python main.py --rss-ingest --no-applications --no-purge",
        "python notify_accepted.py",
    ]


@pytest.mark.parametrize(("key", "value"), [
    ("ENABLED", "yes"),
    ("CRON", "invalid"),
    ("TIME_ZONE", "Invalid/Zone"),
])
def test_invalid_managed_config_fails_fast(schedules_file, monkeypatch, key, value):
    seed_schedules(schedules_file)
    original = schedules_file.read_bytes()
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    monkeypatch.setenv(f"PROJECT_BOT_RSS_SCHEDULE_{key}", value)
    with pytest.raises(ValueError):
        start_manager()
    assert schedules_file.read_bytes() == original


def test_managed_schedule_is_read_only_over_http(schedules_file, monkeypatch):
    import server_enhanced

    seed_schedules(schedules_file)
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    manager = start_manager()
    monkeypatch.setattr(server_enhanced, "scheduler_manager", manager)
    manager.scheduler.start(paused=True)
    try:
        client = server_enhanced.app.test_client()
        base = "/api/v1/schedules"

        listed = {item["id"]: item for item in client.get(base).get_json()}
        assert listed["existing-rss"]["managed"] is True
        assert listed["custom"]["managed"] is False
        assert client.get(f"{base}/existing-rss/runs").status_code == 200

        dispatched = Event()
        monkeypatch.setattr(
            manager,
            "_execute_workflow",
            lambda sid: dispatched.set() if sid == "existing-rss" else None,
        )
        assert client.post(f"{base}/existing-rss/run").status_code == 200
        assert dispatched.wait(timeout=2)

        assert client.put(f"{base}/existing-rss", json={"cron_schedule": "0 * * * *"}).status_code == 409
        assert client.post(f"{base}/existing-rss/toggle").status_code == 409
        assert client.delete(f"{base}/existing-rss").status_code == 409
        assert client.put(f"{base}/custom", json={"cron_schedule": "0 * * * *"}).status_code == 200
    finally:
        manager.stop()


def test_managed_email_schedule_creates_default_alongside_rss(schedules_file, monkeypatch):
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "rss-local")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "true")
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_ID", "email-local")
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_ENABLED", "true")
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_CRON", "*/10 * * * *")
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_TIME_ZONE", "UTC")

    manager = start_manager()
    assert {job.id for job in manager.scheduler.get_jobs()} == {"job_rss-local", "job_email-local"}
    email_schedule = manager.get_schedule("email-local")
    assert email_schedule.cron_schedule == "*/10 * * * *"
    assert email_schedule.timezone == "UTC"
    assert [step.command for step in email_schedule.cli_commands] == [
        "python main.py --email-ingest --no-applications --no-purge",
        "python notify_accepted.py",
    ]
    assert manager.is_managed_schedule("rss-local")
    assert manager.is_managed_schedule("email-local")


def test_managed_email_and_rss_duplicate_id_fails_fast(schedules_file, monkeypatch):
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "same-id")
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_ID", "same-id")
    with pytest.raises(ValueError, match="must be distinct"):
        start_manager()


@pytest.mark.parametrize(("key", "value"), [
    ("ENABLED", "yes"),
    ("CRON", "invalid"),
    ("TIME_ZONE", "Invalid/Zone"),
])
def test_invalid_managed_email_config_fails_fast(schedules_file, monkeypatch, key, value):
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_ID", "email-local")
    monkeypatch.setenv(f"PROJECT_BOT_EMAIL_SCHEDULE_{key}", value)
    with pytest.raises(ValueError):
        start_manager()


def test_managed_email_schedule_is_read_only_over_http(schedules_file, monkeypatch):
    import server_enhanced

    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_ID", "email-local")
    monkeypatch.setenv("PROJECT_BOT_EMAIL_SCHEDULE_ENABLED", "true")
    manager = start_manager()
    monkeypatch.setattr(server_enhanced, "scheduler_manager", manager)
    manager.scheduler.start(paused=True)
    try:
        client = server_enhanced.app.test_client()
        base = "/api/v1/schedules"

        listed = {item["id"]: item for item in client.get(base).get_json()}
        assert listed["email-local"]["managed"] is True
        assert client.put(f"{base}/email-local", json={"cron_schedule": "0 * * * *"}).status_code == 409
        assert client.post(f"{base}/email-local/toggle").status_code == 409
        assert client.delete(f"{base}/email-local").status_code == 409
    finally:
        manager.stop()
