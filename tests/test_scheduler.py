import logging
import threading
from pathlib import Path

import pytest

from app.scheduler import (
    DailyCASScheduler,
    SchedulerConfig,
    SchedulerExecutionInProgress,
)


class FakeScheduler:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.running = False
        self.job = None

    def add_job(self, function, **kwargs):
        self.job = (function, kwargs)

    def start(self):
        self.running = True

    def shutdown(self, wait=True):
        self.running = False
        self.wait = wait


def test_scheduler_defaults_to_disabled_from_environment(monkeypatch):
    monkeypatch.delenv("CAS_SCHEDULER_ENABLED", raising=False)
    monkeypatch.delenv("CAS_SCHEDULER_DAILY_TIME", raising=False)
    monkeypatch.delenv("CAS_SCHEDULER_TIMEZONE", raising=False)

    config = SchedulerConfig.from_environment()

    assert config == SchedulerConfig(enabled=False, daily_time=None, timezone="UTC")


def test_disabled_scheduler_does_not_start_automatically():
    scheduler = DailyCASScheduler(lambda: [], lambda: [], config=SchedulerConfig())

    assert scheduler.start() is False
    assert scheduler.running is False
    assert scheduler.shutdown() is False


def test_scheduler_manual_execution_uses_injected_providers_and_logs_counts(caplog):
    reports = [{"filename": "one.pdf", "pdf_bytes": b"pdf"}]
    references = [{"isin": "TEST1", "nav": 10}]
    captured = {}

    def batch_processor(provided_reports, reference_data=None):
        captured["reports"] = provided_reports
        captured["reference_data"] = reference_data
        return {
            "results": [],
            "summary": {
                "total_reports": 1,
                "successful_reports": 1,
                "failed_reports": 0,
                "total_holdings_processed": 3,
            },
        }

    scheduler = DailyCASScheduler(
        lambda: reports,
        lambda: references,
        config=SchedulerConfig(),
        batch_processor=batch_processor,
    )

    with caplog.at_level(logging.INFO, logger="app.scheduler"):
        result = scheduler.run_now()

    assert result["summary"]["successful_reports"] == 1
    assert result["summary"]["job_id"]
    assert result["summary"]["execution_date"]
    assert result["summary"]["processing_duration_seconds"] >= 0
    assert result["summary"]["individual_results"] == []
    assert captured == {"reports": reports, "reference_data": references}
    completed = next(record for record in caplog.records if record.event == "cas_batch_completed")
    assert completed.total_reports == 1
    assert completed.total_holdings_processed == 3
    assert completed.duration_seconds >= 0


def test_scheduler_forwards_database_provider_without_loading_reference_rows():
    reports = [{"filename": "one.pdf", "pdf_bytes": b"pdf"}]
    provider = type("DatabaseProvider", (), {
        "source": "provider-a",
        "get_reference_data": lambda self: pytest.fail(
            "scheduler must forward the provider, not load rows itself"
        ),
        "get_nav_on_or_before": lambda self, *args: None,
    })()
    captured = {}

    def batch_processor(provided_reports, **kwargs):
        captured["reports"] = provided_reports
        captured.update(kwargs)
        return {"results": [], "summary": {}}

    scheduler = DailyCASScheduler(
        reports_provider=lambda: reports,
        database_reference_provider=provider,
        config=SchedulerConfig(),
        batch_processor=batch_processor,
    )

    scheduler.run_now()

    assert captured == {
        "reports": reports,
        "database_reference_provider": provider,
    }


def test_database_provider_failure_does_not_call_csv_provider():
    from app.services.batch_processor import process_cas_batch
    from app.services.job_store import InMemoryJobStore

    class UnavailableDatabaseProvider:
        source = "provider-a"

        def get_reference_data(self):
            raise RuntimeError("database reference is unavailable")

        def get_nav_on_or_before(self, isin, statement_date, source=None):
            raise AssertionError("lookup cannot run after reference retrieval fails")

    def csv_provider_must_not_run():
        pytest.fail("database mode invoked the CSV provider")

    def isolated_batch(reports, *, database_reference_provider):
        return process_cas_batch(
            reports,
            database_reference_provider=database_reference_provider,
            job_store=InMemoryJobStore(),
        )

    scheduler = DailyCASScheduler(
        reports_provider=lambda: [{
            "filename": "database-failure.pdf",
            "pdf_bytes": b"database provider failure",
        }],
        reference_data_provider=csv_provider_must_not_run,
        database_reference_provider=UnavailableDatabaseProvider(),
        config=SchedulerConfig(),
        batch_processor=isolated_batch,
    )

    result = scheduler.run_now()

    assert result["summary"]["failed_reports"] == 1
    assert result["results"][0]["error"]["code"] == "reference_data_error"


def test_scheduler_failure_is_logged_and_does_not_stop_scheduler(caplog):
    scheduler = DailyCASScheduler(
        lambda: [],
        lambda: [],
        config=SchedulerConfig(enabled=True, daily_time="23:59", timezone="UTC"),
        scheduler_factory=FakeScheduler,
        batch_processor=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("failure")),
    )
    scheduler.start()

    with caplog.at_level(logging.ERROR, logger="app.scheduler"):
        assert scheduler._run_scheduled_job() is None

    assert scheduler.running is True
    failure = next(record for record in caplog.records if record.event == "cas_batch_failed")
    assert failure.trigger == "scheduled"
    assert failure.duration_seconds >= 0
    assert scheduler.shutdown() is True
    assert scheduler.running is False


def test_daily_schedule_uses_configured_time_timezone_and_single_instance():
    scheduler = DailyCASScheduler(
        lambda: [],
        lambda: [],
        config=SchedulerConfig(enabled=True, daily_time="04:35", timezone="Asia/Kolkata"),
        scheduler_factory=FakeScheduler,
    )

    assert scheduler.start() is True
    instance = scheduler._scheduler
    assert instance.options == {"timezone": "Asia/Kolkata"}
    function, options = instance.job
    assert function == scheduler._run_scheduled_job
    assert options["id"] == "daily_cas_batch"
    assert options["max_instances"] == 1
    assert options["coalesce"] is True
    assert str(options["trigger"].timezone) == "Asia/Kolkata"
    assert scheduler.start() is True
    assert scheduler.shutdown(wait=False) is True
    assert instance.wait is False


@pytest.mark.parametrize("daily_time", [None, "4:35", "24:00", "12:60", "bad"])
def test_scheduler_rejects_invalid_daily_times(daily_time):
    scheduler = DailyCASScheduler(
        lambda: [],
        lambda: [],
        config=SchedulerConfig(enabled=True, daily_time=daily_time, timezone="UTC"),
        scheduler_factory=FakeScheduler,
    )

    with pytest.raises(ValueError, match="HH:MM"):
        scheduler.start()


def test_manual_executions_cannot_overlap():
    entered_provider = threading.Event()
    release_provider = threading.Event()

    def reports_provider():
        entered_provider.set()
        assert release_provider.wait(timeout=3)
        return []

    scheduler = DailyCASScheduler(
        reports_provider,
        lambda: [],
        config=SchedulerConfig(),
        batch_processor=lambda *args, **kwargs: {"summary": {}},
    )
    first_result = []
    thread = threading.Thread(target=lambda: first_result.append(scheduler.run_now()))
    thread.start()
    assert entered_provider.wait(timeout=3)

    with pytest.raises(SchedulerExecutionInProgress):
        scheduler.run_now()

    release_provider.set()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert len(first_result) == 1


def test_local_providers_supply_existing_fixtures_and_reference_csv():
    from app.services.daily_cas_workflow import (
        LocalArbitrageCSVProvider,
        LocalSyntheticCASReportsProvider,
    )

    reports = LocalSyntheticCASReportsProvider(fixtures=["cas_demo", "cas_password_protected"])()
    references = LocalArbitrageCSVProvider()()

    assert [report["filename"] for report in reports] == [
        "cas_demo.pdf", "cas_password_protected.pdf"
    ]
    assert all(Path(report["pdf_path"]).is_file() for report in reports)
    assert "password" in reports[1]
    assert references and all(row.get("isin") and row.get("nav") for row in references)


def test_default_local_daily_workflow_runs_batch_and_returns_summary():
    from app.services.daily_cas_workflow import build_local_daily_scheduler

    result = build_local_daily_scheduler(fixtures=["cas_demo"]).run_now()

    assert result["summary"]["total_reports"] == 1
    assert result["summary"]["successful_reports"] == 1
    assert result["summary"]["failed_reports"] == 0
    assert result["summary"]["individual_results"][0]["job"]["job_id"]
