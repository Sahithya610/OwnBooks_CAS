"""Scheduler and request telemetry with simulated state, no scheduler or external IO."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.scraping import runtime_snapshot as live
from app.scraping.monitoring import ProcessEvents, RecoveryEvent, execution, process_events
from app.scraping.rate_limiter import FetchStatusError, RequestCoordinator, RequestDeferred, RetryPolicy
from app.scraping.schedule_config import ScheduleConfig

NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


def fake_scheduler():
    guard = SimpleNamespace(is_owned=True, ownership_lost=asyncio.Event(),
                            owned_pid=42, last_verified_at=NOW)
    return SimpleNamespace(
        _guard=guard, _worker=SimpleNamespace(monitoring_id="abc"),
        _recovery=SimpleNamespace(last_scan_ok=True),
        _lost=asyncio.Event(), _tasks={Mock(done=lambda: False): "consumer"},
        _queue=Mock(qsize=lambda: 2), _busy={}, _failure=None, _stopping=False,
        _running=True, _reason=None, coordinator=RequestCoordinator(),
        config=ScheduleConfig(queue_capacity=4, worker_count=1), last_slot=NOW,
        last_recovery_scan=NOW, unexpected_consumer_exits=0,
    )


def test_lifecycle_and_queue():
    s = fake_scheduler()
    monitor = live.RuntimeMonitor(s)
    sample = monitor.sample(NOW).scheduler
    assert sample.state == "RUNNING" and sample.owned and sample.backend_pid == 42
    assert sample.queue_utilization_percent == 50 and sample.next_slot > NOW
    assert sample.active_consumers == sample.idle_workers == 1
    s._busy[object()] = object()
    assert monitor.sample(NOW).scheduler.busy_workers == 1
    s._stopping = True
    assert monitor.sample(NOW).scheduler.state == "STOPPING"
    assert monitor.sample(NOW, final=True).scheduler.state == "STOPPED"
    assert monitor.sample(NOW, failed=True).scheduler.state == "UNEXPECTED_TERMINATION"
    s._guard.ownership_lost.set()
    lost = monitor.sample(NOW, failed=True).scheduler
    assert lost.state == "OWNERSHIP_LOST" and not lost.owned and lost.backend_pid is None


def test_not_started_stale_and_corrupt_samples(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.json"
    monkeypatch.setattr(live, "snapshot_path", lambda: path)
    assert live.read_snapshot(NOW).scheduler.state == "NOT_STARTED"
    sample = live.RuntimeMonitor(fake_scheduler()).sample(NOW)
    live.publish(path, sample)
    assert live.read_snapshot(NOW).scheduler.backend_pid == 42
    stale = live.read_snapshot(NOW + timedelta(minutes=1))
    assert stale.scheduler.state == "UNRESPONSIVE" and stale.scheduler.owned is None
    assert stale.providers is None and stale.activity is None
    path.write_text("invalid", encoding="utf-8")
    assert live.read_snapshot(NOW).scheduler.state == "UNAVAILABLE"


@pytest.mark.parametrize("state,pid", [
    ("UNAVAILABLE", 0), ("NOT_STARTED", 42), ("UNEXPECTED_TERMINATION", 42),
    ("RUNNING", 0), ("RUNNING", -1),
])
def test_inconsistent_snapshot_cannot_assert_ownership(tmp_path, state, pid):
    sample = live.RuntimeMonitor(fake_scheduler()).sample(NOW).model_dump(mode="json")
    sample["scheduler"].update(state=state, owned=True, backend_pid=pid)
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample), encoding="utf-8")
    result = live.load_snapshot(path, NOW).scheduler
    assert result.state == state and result.backend_pid is None and result.owned is not True


def test_local_counters_and_log_sanitization(caplog):
    events = ProcessEvents(uuid4())
    token = process_events.set(events)
    run_id, target_id = uuid4(), uuid4()
    context = execution.set((run_id, target_id, "secret-worker", "fund.invalid"))
    try:
        with caplog.at_level("INFO", logger="scraping.recovery"):
            RecoveryEvent("claimed", attempt_number=2).emit()
            RecoveryEvent("success").emit()
            RecoveryEvent("failed", failure_category="WORKER_INTERRUPTED").emit()
            RecoveryEvent("lease_expired").emit()
            RecoveryEvent("retry_scheduled", failure_category="WORKER_INTERRUPTED", expired=True).emit()
            RecoveryEvent("circuit_opened").emit()
            RecoveryEvent("stale_write").emit()
            RecoveryEvent("job_recovered", domain="https://user:secret@bad/?password=secret").emit()
        assert "secret" not in caplog.text
        entry = json.loads(caplog.records[-1].getMessage())
        assert entry["scheduler_id"] == str(events.scheduler_id)
        assert entry["scrape_run_id"] == str(run_id) and entry["target_id"] == str(target_id)
        a = events.activity
        assert a.successful == a.failed == a.job_retries == a.stale_writes == 1
        assert a.circuit_activations == a.recovered == 1 and a.interruptions == 2
    finally:
        execution.reset(context)
        process_events.reset(token)


def test_provider_retries_and_deferrals():
    async def scenario():
        timer = [0.0]

        async def sleep(seconds):
            timer[0] += seconds

        async def resolve():
            return "synthetic"

        budget = RequestCoordinator(clock=lambda: timer[0], sleep=sleep, random_sample=lambda: 0,
                                    retry=RetryPolicy(max_retries=1))
        url = "https://fund.invalid/?key=secret"

        async def send(address, report):
            counters, = budget.snapshot()
            assert counters.concurrent == 1
            if counters.requests == 1:
                report(503, "2", None)
                raise FetchStatusError(503)
            report(200, None, None)
            return "complete"

        assert await budget.get(url, resolve, send) == "complete"
        stats, = budget.snapshot()
        assert stats.requests == 2 and stats.http_retries == 1
        assert stats.http_5xx == stats.successful == stats.failed == 1
        assert stats.average_seconds is not None and stats.concurrent == 0
        assert stats.retry_after_seconds == 2
        assert "secret" not in stats.model_dump_json()

        async def throttle(address, report):
            report(429, "120", None)
            raise FetchStatusError(429)

        with pytest.raises(RequestDeferred):
            await budget.get(url, resolve, throttle)
        stats, = budget.snapshot()
        assert stats.http_429 == stats.deferrals == 1 and stats.cooldown_active
        assert stats.cooldown_seconds == 120 and stats.retry_after_count == 2
        assert stats.requests == 3 and stats.http_retries == 1
        assert RequestCoordinator().snapshot() == []

    asyncio.run(scenario())
