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
    monkeypatch.setenv("LLM_ENABLED", "false")
    for key in ("ID", "ENABLED", "CRON", "TIME_ZONE"):
        monkeypatch.delenv(f"PROJECT_BOT_RSS_SCHEDULE_{key}", raising=False)
    return path


def start_manager():
    # Use isolated manager instances to simulate restarts without sharing the singleton.
    manager = object.__new__(SchedulerManager)
    manager.__init__()
    return manager


def seed_schedules(path, *, command="python main.py --rss-ingest --no-applications --no-purge", environment=None):
    managed = Schedule(
        id="existing-rss",
        name="Freelancermap RSS",
        description="Previous weekday schedule",
        enabled=True,
        workflow_type="cli_sequence",
        cli_commands=[
            CommandStep(command, "Existing RSS step", environment=environment),
            CommandStep("python notify_accepted.py", "Existing digest step"),
        ],
        cron_schedule="*/15 7-23 * * mon-fri",
        timezone="Europe/Berlin",
        last_status="success",
        execution_history=[ExecutionResult("first-run", "2026-12-04T23:45:00", status="success")],
    )
    custom = Schedule("custom", "Custom schedule", "", True, "cli_sequence")
    path.write_text(json.dumps({"schedules": [asdict(managed), asdict(custom)]}))


def test_configuration_takes_precedence_after_restart(schedules_file, monkeypatch):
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
    trigger = manager.scheduler.get_job("job_existing-rss").trigger
    assert str(trigger.timezone) == "UTC"
    saturday = datetime.fromisoformat("2026-12-05T23:59:00+00:00")
    assert trigger.get_next_fire_time(None, saturday).isoformat() == "2026-12-06T00:00:00+00:00"
    assert schedule.last_status == "success"
    assert schedule.execution_history[0].run_id == "first-run"
    assert [step.command for step in schedule.cli_commands] == [
        "python main.py --rss-ingest --no-applications --no-purge",
        "python notify_accepted.py",
    ]
    assert [step.name for step in schedule.cli_commands] == ["Existing RSS step", "Existing digest step"]
    manager._save_schedules()

    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "false")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_CRON", "0 * * * *")
    restarted = start_manager()
    assert [job.id for job in restarted.scheduler.get_jobs()] == ["job_custom"]
    schedule = restarted.get_schedule("existing-rss")
    assert not schedule.enabled
    assert schedule.cron_schedule == "0 * * * *"
    assert schedule.execution_history[0].run_id == "first-run"

    monkeypatch.delenv("PROJECT_BOT_RSS_SCHEDULE_ID")
    legacy = start_manager()
    assert not legacy.is_managed_schedule("existing-rss")
    assert legacy.get_schedule("existing-rss").cron_schedule == "*/15 * * * *"
    assert legacy.get_schedule("existing-rss").execution_history[0].run_id == "first-run"


def test_fresh_deployment_and_legacy_default(schedules_file, monkeypatch):
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "new-rss")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "true")
    manager = start_manager()
    assert [job.id for job in manager.scheduler.get_jobs()] == ["job_new-rss"]
    schedule = manager.get_schedule("new-rss")
    assert schedule.cron_schedule == "*/15 * * * *"
    assert [step.command for step in schedule.cli_commands] == [
        "python main.py --rss-ingest --no-applications --no-purge", "python notify_accepted.py",
    ]

    monkeypatch.delenv("PROJECT_BOT_RSS_SCHEDULE_ID")
    seed_schedules(schedules_file)
    legacy = start_manager()
    assert not legacy.is_managed_schedule("existing-rss")
    assert legacy.get_schedule("existing-rss").cron_schedule == "*/15 7-23 * * mon-fri"
    assert legacy.toggle_schedule("existing-rss").enabled is False


def test_can_add_managed_rss_alongside_unrelated_schedules(schedules_file, monkeypatch):
    custom = Schedule("custom", "Custom schedule", "", True, "cli_sequence",
                      cli_commands=[CommandStep(123, "Malformed legacy step")])
    schedules_file.write_text(json.dumps({"schedules": [asdict(custom)]}))
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "new-rss")
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ENABLED", "true")
    assert {job.id for job in start_manager().scheduler.get_jobs()} == {"job_custom", "job_new-rss"}


@pytest.mark.parametrize("schedule_id", ["wrong-id", "custom"])
def test_wrong_id_cannot_start_a_second_scan(schedules_file, monkeypatch, schedule_id):
    seed_schedules(schedules_file)
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", schedule_id)
    with pytest.raises(ValueError, match="must select the only existing built-in local RSS workflow"):
        start_manager()


def test_equivalent_quoted_rss_command_is_recognized(schedules_file, monkeypatch):
    command = 'python3 "main.py" --no-purge --rss-ingest --no-applications'
    seed_schedules(schedules_file, command=command)
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    assert start_manager().get_schedule("existing-rss").cli_commands[0].command == command


def test_workflow_with_other_arguments_is_not_adopted(schedules_file, monkeypatch):
    command = "python main.py --email-ingest --rss-ingest --no-applications --no-purge"
    seed_schedules(schedules_file, command=command)
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    with pytest.raises(ValueError, match="must select the only existing built-in local RSS workflow"):
        start_manager()


def test_workflow_with_extra_steps_is_not_adopted(schedules_file, monkeypatch):
    seed_schedules(schedules_file)
    data = json.loads(schedules_file.read_text())
    extra_step = CommandStep("python main.py --generate-applications", "Other step")
    data["schedules"][0]["cli_commands"].append(asdict(extra_step))
    schedules_file.write_text(json.dumps(data))
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    with pytest.raises(ValueError, match="must select the only existing built-in local RSS workflow"):
        start_manager()


def test_two_builtin_rss_workflows_cannot_be_adopted(schedules_file, monkeypatch):
    seed_schedules(schedules_file)
    data = json.loads(schedules_file.read_text())
    data["schedules"].append(dict(data["schedules"][0], id="other-rss", enabled=False))
    schedules_file.write_text(json.dumps(data))
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "other-rss")
    with pytest.raises(ValueError, match="must select the only existing built-in local RSS workflow"):
        start_manager()


def test_workflow_cannot_override_local_mode(schedules_file, monkeypatch):
    seed_schedules(schedules_file, environment={"llm_enabled": "true"})
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    with pytest.raises(ValueError, match="must not enable LLM evaluation"):
        start_manager()


def test_managed_rss_requires_local_mode(schedules_file, monkeypatch):
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "new-rss")
    monkeypatch.setenv("LLM_ENABLED", "true")
    with pytest.raises(ValueError, match="require LLM_ENABLED=false"):
        start_manager()


@pytest.mark.parametrize(("key", "value"), [
    ("ENABLED", "yes"),
    ("CRON", "invalid"),
    ("TIME_ZONE", "Invalid/Zone"),
])
def test_invalid_deployment_configuration_fails_at_startup(schedules_file, monkeypatch, key, value):
    seed_schedules(schedules_file)
    original = schedules_file.read_bytes()
    monkeypatch.setenv("PROJECT_BOT_RSS_SCHEDULE_ID", "existing-rss")
    monkeypatch.setenv(f"PROJECT_BOT_RSS_SCHEDULE_{key}", value)
    with pytest.raises(ValueError, match="(managed RSS schedule|PROJECT_BOT_RSS_SCHEDULE_ENABLED)"):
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

        def record_dispatch(schedule_id):
            if schedule_id == "existing-rss":
                dispatched.set()

        monkeypatch.setattr(manager, "_execute_workflow", record_dispatch)
        assert client.post(f"{base}/existing-rss/run").status_code == 200
        assert dispatched.wait(timeout=2)
        assert client.put(f"{base}/existing-rss", json={"cron_schedule": "0 * * * *"}).status_code == 409
        assert client.post(f"{base}/existing-rss/toggle").status_code == 409
        assert client.delete(f"{base}/existing-rss").status_code == 409
        assert client.put(f"{base}/custom", json={"cron_schedule": "0 * * * *"}).status_code == 200
        duplicate = {
            "name": "Another RSS scan",
            "description": "",
            "workflow_type": "cli_sequence",
            "cli_commands": [{"command": "python main.py --no-applications --rss-ingest --no-purge", "name": "RSS"}],
            "cron_schedule": "0 * * * *",
        }
        assert client.post(base, json=duplicate).status_code == 409
        assert client.post(f"{base}/cli", json=duplicate).status_code == 409
        assert client.put(f"{base}/custom", json={"cli_commands": duplicate["cli_commands"]}).status_code == 409
    finally:
        manager.stop()
