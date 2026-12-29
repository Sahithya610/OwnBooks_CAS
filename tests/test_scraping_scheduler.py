"""Offline scheduler tests. Run with --noconftest to bypass CAS schema setup."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from unittest.mock import ANY, AsyncMock, Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import attributes, sessionmaker

from app.scraping.adapters import AdapterRegistry, NAVBatch, NAVResult
from app.scraping.models import NAVObservation, ScrapeRun, ScrapeTarget
from app.scraping.persistence import CircuitPolicy, RunClaim, RunStateError, ScrapePersistence
from app.scraping.monitoring import RecoveryEvent
from app.scraping.retry_policy import Category, Failure, interruption
from app.scraping.rate_limiter import RequestCoordinator, RequestDeferred
from app.scraping.run_scheduler import build_scheduler, serve
from app.scraping.scheduler import ScheduleConfig, ScrapeScheduler
from app.scraping.worker import RunResult, ScrapeWorker


DAY = date(2026, 12, 28)
UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
FIRST = datetime(2026, 12, 28, 11, 30, tzinfo=UTC)
SECOND = FIRST + timedelta(minutes=30)


def test_eight_local_slots_and_exclusive_end():
    config = ScheduleConfig()
    slots = config.slots(DAY)
    assert [slot.strftime("%H:%M") for slot in slots] == [
        "17:00", "17:30", "18:00", "18:30", "19:00", "19:30", "20:00", "20:30",
    ]
    assert all(slot.tzinfo == IST for slot in slots)
    assert slots[0] == FIRST
    assert config.due(FIRST - timedelta(seconds=1)) == ()
    assert config.due(FIRST + timedelta(hours=4)) == ()
    assert config.due(FIRST + timedelta(days=1)) == (FIRST + timedelta(days=1),)


def test_custom_intervals_and_catch_up_cutoff():
    config = ScheduleConfig(interval_minutes=45, end=time(19), max_catch_up_minutes=10)
    assert config.times() == (time(17), time(17, 45), time(18, 30))
    assert config.due(FIRST + timedelta(minutes=11)) == ()
    assert config.due(FIRST + timedelta(minutes=53)) == (FIRST + timedelta(minutes=45),)


def test_dst_gap_and_fold_are_not_replayed():
    config = ScheduleConfig(timezone="America/New_York", start=time(1), end=time(4))
    spring = config.slots(date(2026, 3, 8))
    assert [slot.hour for slot in spring] == [1, 1, 3, 3]
    fall = config.slots(date(2026, 11, 1))
    assert len(fall) == 6 and all(slot.fold == 0 for slot in fall)


@pytest.mark.parametrize("changes", [
    {"worker_count": 0}, {"queue_capacity": -1}, {"interval_minutes": 0},
    {"start": time(21)}, {"end": time(16)}, {"max_catch_up_minutes": -1},
    {"misfire_grace_seconds": 0}, {"shutdown_timeout": float("inf")},
    {"timezone": "No/SuchZone"}, {"start": time(17, 0, 1)},
])
def test_invalid_settings(changes):
    with pytest.raises((ValueError, ZoneInfoNotFoundError)):
        ScheduleConfig(**changes)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    # Separate file per test allows real independent threads without PostgreSQL.
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: FIRST)
    engine = create_engine("sqlite:///" + (tmp_path / "slots.db").as_posix())
    ScrapeTarget.__table__.create(engine)
    ScrapeRun.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    # SQLite drops offsets on DATETIME writes. This fresh, fixture-owned file
    # stores NAV timestamps in UTC, so only these sessions can restore that zone.
    nav_times = ("scraped_at", "source_updated_at")

    @event.listens_for(sessions, "before_flush")
    def store_nav_utc(session, flush_context, instances):
        for row in session.new | session.dirty:
            if isinstance(row, NAVObservation):
                for field in nav_times:
                    value = getattr(row, field)
                    if value is not None:
                        if value.utcoffset() is None:
                            raise ValueError(f"Expected timezone-aware NAV {field}")
                        setattr(row, field, value.astimezone(UTC))

    @event.listens_for(sessions, "loaded_as_persistent")
    def load_nav_utc(session, row):
        if isinstance(row, NAVObservation):
            for field in nav_times:
                value = getattr(row, field)
                if value is not None and value.tzinfo is None:
                    attributes.set_committed_value(row, field, value.replace(tzinfo=UTC))

    try:
        yield ScrapePersistence(sessions), sessions
    finally:
        engine.dispose()


def add_target(sessions, *, active=True, created=FIRST - timedelta(days=1)):
    target = ScrapeTarget(
        id=uuid4(), company_name="Test", website_url=f"https://example.org/{uuid4()}",
        domain="example.org", is_active=active, created_at=created,
    )
    with sessions.begin() as db:
        db.add(target)
    return target.id


def scheduled(sessions, target_id, slot):
    key = uuid4()
    with sessions.begin() as db:
        db.add(ScrapeRun(id=key, target_id=target_id, scheduled_at=slot, execution_origin="SCHEDULED"))
    return key


def test_slot_creation_active_only_preserves_existing_runs(storage):
    store, sessions = storage
    active = add_target(sessions)
    add_target(sessions, active=False)
    add_target(sessions, created=SECOND)
    assert store.prepare_slot(FIRST) == 1
    run_id, = store.pending_ids(FIRST, None, 10)
    assert store.prepare_slot(FIRST) == 0
    assert store.pending_ids(FIRST, None, 10) == [run_id]
    claim = store.claim_pending(run_id, FIRST)
    assert claim.target.id == active
    with pytest.raises(RunStateError):
        store.claim_pending(run_id, FIRST)
    with pytest.raises(RunStateError):
        store.record_failure(run_id, "Unowned write")
    store.fail_attempt(run_id, claim.token, Failure(Category.INVALID), "Original error")
    assert store.prepare_slot(FIRST) == 0
    assert store.pending_ids(FIRST, None, 10) == []
    assert store.prepare_slot(SECOND) == 2
    with sessions() as db:
        original = db.get(ScrapeRun, run_id)
        assert original.status == "FAILED" and original.error_message == "Original error"


def test_expired_claim_and_retry_fencing(storage, monkeypatch):
    store, sessions = storage
    add_target(sessions)
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    store.prepare_slot(FIRST)
    run_id, = store.pending_ids(FIRST, None, 1)
    first = store.claim_pending(run_id, FIRST)
    now += timedelta(seconds=30)
    store.renew_lease(run_id, first.token)
    now += timedelta(seconds=100)
    assert store.recover_expired_leases() == 0
    now += timedelta(seconds=21)
    with pytest.raises(RunStateError):
        store.renew_lease(run_id, first.token)
    assert store.recover_expired_leases() == 1
    assert store.recover_expired_leases() == 0
    assert store.due_retries() == []
    with pytest.raises(RunStateError):
        store.claim_pending(run_id, FIRST)
    now += timedelta(seconds=76)
    assert store.due_retries() == [(run_id, FIRST)]
    second = store.claim_pending(run_id, FIRST)
    assert first.token != second.token
    with pytest.raises(RunStateError):
        store.fail_attempt(run_id, first.token, Failure(Category.INVALID), "Stale")
    with pytest.raises(RunStateError):
        store.save_results(run_id, [NAVResult(
            fund_name="Example", observation_date=DAY, closing_nav=Decimal("10.01"),
            scraped_at=FIRST, source_name="Example", source_identifier="A",
        )], token=first.token)
    assert store.fail_attempt(run_id, second.token, Failure(Category.TIMEOUT, True),
                              "Timeout") == "PENDING"
    now += timedelta(minutes=25)
    assert store.expire_pending(FIRST) == 1
    with sessions() as db:
        run = db.get(ScrapeRun, run_id)
        assert run.status == "FAILED" and run.retry_count == 1
        assert run.next_retry_at is None and run.lease_token is None


def test_concurrent_slot_creation_and_bounded_pages(storage):
    store, sessions = storage
    for _ in range(3):
        add_target(sessions)
    barrier = Barrier(2, timeout=5)

    def create():
        barrier.wait()
        return store.prepare_slot(FIRST)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(create) for _ in range(2)]
        assert sorted(job.result() for job in jobs) == [0, 3]
    first = store.pending_ids(FIRST, None, 2)
    last = store.pending_ids(FIRST, first[-1], 2)
    assert len(first) == 2 and len(last) == 1
    assert len(set(first + last)) == 3


def test_deactivated_after_enqueue_skips_collection(storage):
    store, sessions = storage
    target_id = add_target(sessions)
    store.prepare_slot(FIRST)
    run_id, = store.pending_ids(FIRST, None, 1)
    with sessions.begin() as db:
        db.get(ScrapeTarget, target_id).is_active = False
    worker = ScrapeWorker(Mock(), Mock(), store)
    assert asyncio.run(worker.run_pending(run_id, FIRST)).status == "SKIPPED"
    with sessions() as db:
        assert db.get(ScrapeRun, run_id).status == "SKIPPED"


def make_service(store, worker, now=FIRST, **options):
    factory = Mock()
    scheduler = ScrapeScheduler(
        store, worker, config=ScheduleConfig(**options),
        clock=lambda: now, scheduler_factory=factory,
    )
    return scheduler, factory


def test_daily_registration_and_idempotent_lifecycle():
    async def scenario():
        scheduler, factory = make_service(Mock(), Mock(), now=FIRST - timedelta(hours=2))
        await asyncio.gather(scheduler.start(), scheduler.start())
        backend = factory.return_value
        factory.assert_called_once()
        backend.start.assert_called_once()
        jobs = backend.add_job.call_args_list
        assert len(jobs) == 8
        assert len({job.kwargs["id"] for job in jobs}) == 8
        for job, expected in zip(jobs, scheduler.config.slots(DAY)):
            assert job.kwargs["trigger"].get_next_fire_time(None, FIRST - timedelta(hours=1)) == expected
            assert job.kwargs["max_instances"] == 1 and job.kwargs["coalesce"]
        await scheduler.shutdown()
        await scheduler.shutdown()
        backend.shutdown.assert_called_once_with(wait=False)

    asyncio.run(scenario())


def test_recovery_preserves_original_time_and_suppresses_duplicate_dispatch(storage, monkeypatch):
    store, sessions = storage
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: SECOND + timedelta(minutes=7))
    target_id = add_target(sessions)
    pending = scheduled(sessions, target_id, SECOND)
    old = scheduled(sessions, target_id, FIRST)
    completed = store.create_run(add_target(sessions), SECOND)
    store.record_failure(completed, "Already processed")

    async def scenario():
        called = asyncio.Event()
        release = asyncio.Event()

        async def process(run_id, slot):
            called.set()
            await release.wait()
            owner = store.claim_pending(run_id, slot)
            store.fail_attempt(run_id, owner.token, Failure(Category.HTTP), "Simulated terminal failure")
            return RunResult(run_id, "FAILED", 503, 0)

        worker = Mock(run_pending=AsyncMock(side_effect=process))
        scheduler, _ = make_service(
            store, worker, now=SECOND + timedelta(minutes=7), max_catch_up_minutes=15,
        )
        await scheduler.start()
        await asyncio.wait_for(called.wait(), 3)
        await asyncio.gather(scheduler.reconcile(), scheduler.reconcile())
        release.set()
        await scheduler.shutdown()
        worker.run_pending.assert_awaited_once_with(pending, SECOND)

    asyncio.run(scenario())
    with sessions() as db:
        assert db.get(ScrapeRun, old).status == "SKIPPED"
        assert db.get(ScrapeRun, pending).status == "FAILED"


def test_bounded_dispatch_worker_failure_and_drain(storage, caplog):
    store, sessions = storage
    for _ in range(8):
        add_target(sessions)

    async def scenario():
        full, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        active = peak = 0
        seen = []

        async def process(run_id, slot):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            seen.append(run_id)
            try:
                if len(seen) == 2:
                    full.set()
                await release.wait()
                if run_id == seen[0]:
                    raise RuntimeError("worker failed")
                if len(seen) == 8:
                    finished.set()
                return RunResult(run_id, "SUCCESS", 200, 1)
            finally:
                active -= 1

        worker = Mock(run_pending=AsyncMock(side_effect=process))
        scheduler, _ = make_service(store, worker, worker_count=2, queue_capacity=1)
        await scheduler.start()
        await asyncio.wait_for(full.wait(), 3)
        assert scheduler._queue.maxsize == 1 and len(seen) == 2
        release.set()
        await asyncio.wait_for(finished.wait(), 3)
        await scheduler.shutdown()
        assert peak == 2 and len(set(seen)) == len(seen) == 8

    asyncio.run(scenario())
    assert "Scrape execution failed" in caplog.text


def test_shutdown_deadline_preserves_unclaimed_jobs(storage):
    store, sessions = storage
    for _ in range(4):
        add_target(sessions)

    async def scenario():
        started = asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        registry = AdapterRegistry()
        fetcher = Mock(fetch=AsyncMock(side_effect=block))
        with sessions() as db:
            for url in db.scalars(select(ScrapeTarget.website_url)):
                registry.register(url, object())
        scheduler, _ = make_service(
            store, ScrapeWorker(fetcher, registry, store),
            worker_count=1, queue_capacity=1, shutdown_timeout=0.05,
        )
        await scheduler.start()
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(scheduler.shutdown(), 3)

    asyncio.run(scenario())
    with sessions() as db:
        runs = db.scalars(select(ScrapeRun)).all()
        assert len(runs) == 4 and all(run.status == "PENDING" for run in runs)
        interrupted, = [run for run in runs if run.next_retry_at is not None]
        assert interrupted.failure_category == "DEPLOYMENT_SHUTDOWN"
        assert interrupted.retry_count == 0 and interrupted.lease_token is None
        assert all(run.started_at is None for run in runs if run.id != interrupted.id)


def test_shutdown_drains_an_admitted_job():
    async def scenario():
        started, finish, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
        run_id = uuid4()
        store = Mock(prepare_slot=Mock(return_value=1), pending_ids=Mock(side_effect=[[run_id], []]))

        async def process(job_id, slot):
            started.set()
            await finish.wait()
            drained.set()
            return RunResult(job_id, "SUCCESS", 200, 1)

        scheduler, factory = make_service(store, Mock(run_pending=AsyncMock(side_effect=process)))
        factory.return_value.shutdown.side_effect = lambda **kwargs: finish.set()
        await scheduler.start()
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(scheduler.shutdown(), 3)
        assert drained.is_set()

    asyncio.run(scenario())


def test_duplicate_process_cannot_start_scheduler():
    scheduler = AsyncMock()
    with patch("app.scraping.run_scheduler._acquire_guard", side_effect=RuntimeError("already owned")):
        with pytest.raises(RuntimeError, match="already owned"):
            asyncio.run(serve(scheduler, asyncio.Event()))
    scheduler.start.assert_not_awaited()


def test_creation_failure_is_reported_before_dispatch(caplog):
    async def scenario():
        store = Mock()
        store.prepare_slot.side_effect = RuntimeError("private database message")
        scheduler, _ = make_service(store, Mock())
        await scheduler.reconcile()
        store.pending_ids.assert_not_called()

    asyncio.run(scenario())
    assert "Slot creation failed" in caplog.text
    assert "private database message" not in caplog.text


def test_scheduled_provider_cooldown_is_deferred_with_ownership():
    store = Mock(spec=ScrapePersistence)
    store.lease_seconds = 120
    target = ScrapeTarget(id=uuid4(), website_url="https://example.org/nav")
    run_id, token = uuid4(), uuid4()
    store.claim_pending.return_value = RunClaim(target, token)
    store.fail_attempt.return_value = "PENDING"
    registry = AdapterRegistry()

    class DeferredProvider:
        async def collect(self, *, website_url, fetcher):
            raise RequestDeferred(180, 429)

    registry.register(target.website_url, DeferredProvider())
    worker = ScrapeWorker(Mock(), registry, store, worker_id="offline")
    outcome = asyncio.run(worker.run_pending(run_id, FIRST))
    assert outcome == RunResult(run_id, "PENDING", 429, 0)
    store.claim_pending.assert_called_once_with(run_id, FIRST, worker_id="offline")
    store.fail_attempt.assert_called_once_with(
        run_id, token, Failure(Category.COOLDOWN, True, 180),
        "Request deferred by provider cooldown", response_code=429,
    )
    store.save_results.assert_not_called()
    store.create_run.assert_not_called()


def test_shared_coordinator_and_real_worker_with_alternate_bulk_provider():
    store = Mock(spec=ScrapePersistence)
    target = ScrapeTarget(id=uuid4(), website_url="https://example.org/nav")
    token = uuid4()
    store.claim_pending.return_value = RunClaim(target, token)
    store.lease_seconds = 120
    store.save_results.return_value = "SUCCESS"
    budget = RequestCoordinator()
    registry = AdapterRegistry()
    run_id = uuid4()
    price = NAVResult(
        fund_name="Example", observation_date=DAY, closing_nav=Decimal("10.01"),
        scraped_at=FIRST, source_name="Example", source_identifier="A",
    )

    class Bulk:
        async def collect(self, *, website_url, fetcher):
            assert fetcher._coordinator is budget
            return NAVBatch(observations=(price, price), response_code=200)

    registry.register(target.website_url, Bulk())
    scheduler = build_scheduler(registry, coordinator=budget, persistence=store)
    result = asyncio.run(scheduler._worker.run_pending(run_id, FIRST))
    assert result == RunResult(run_id, "SUCCESS", 200, 2)
    store.claim_pending.assert_called_once_with(run_id, FIRST, worker_id=ANY)
    store.create_run.assert_not_called()
    store.start_run.assert_not_called()
    store.save_results.assert_called_once_with(run_id, [price, price], response_code=200, token=token)


def test_suspension_single_probe_and_reset(storage, monkeypatch):
    _, sessions = storage
    store = ScrapePersistence(sessions, circuit=CircuitPolicy(threshold=2))
    target_id = add_target(sessions)
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)

    def attempt():
        key = scheduled(sessions, target_id, now)
        return key, store.claim_pending(key, now)

    for reason in (Category.DATABASE, Category.INTERRUPTED, Category.INVALID, Category.HTTP):
        key, owner = attempt()
        store.fail_attempt(key, owner.token, Failure(reason), "Failure")
        now += timedelta(minutes=1)
    with sessions() as db:
        target = db.get(ScrapeTarget, target_id)
        assert target.is_active and target.consecutive_failures == 2
        assert target.last_failure_category == "HTTP"
    assert attempt()[1] is None
    now += timedelta(hours=1)
    probe_id, probe = attempt()
    now += timedelta(minutes=1)
    assert attempt()[1] is None
    from app.scraping.models import NAVObservation
    NAVObservation.__table__.create(sessions.kw["bind"])
    price = NAVResult(fund_name="A", observation_date=DAY, closing_nav=Decimal("11.3"),
                      scraped_at=now, source_name="Offline", source_identifier="A")
    store.save_results(probe_id, [price], token=probe.token)
    with sessions() as db:
        target = db.get(ScrapeTarget, target_id)
        assert target.is_active and target.consecutive_failures == 0
        assert target.suspended_until is None


def test_restart_delayed_retry_then_poll_and_expire_at_close(storage, monkeypatch):
    store, sessions = storage
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    key = scheduled(sessions, add_target(sessions), FIRST)
    owner = store.claim_pending(key, FIRST)
    store.fail_attempt(key, owner.token, Failure(Category.COOLDOWN, True, 300), "Deferred")

    async def scenario():
        nonlocal now
        called = asyncio.Event()
        first_scan = asyncio.Event()
        original = store.pending_ids
        loop = asyncio.get_running_loop()

        def pending(*args):
            ids = original(*args)
            loop.call_soon_threadsafe(first_scan.set)
            return ids

        monkeypatch.setattr(store, "pending_ids", pending)

        async def process(run_id, slot):
            claim = store.claim_pending(run_id, slot)
            store.fail_attempt(run_id, claim.token, Failure(Category.INVALID), "Bad input")
            called.set()
            return RunResult(run_id, "FAILED", None, 0)

        worker = Mock(run_pending=AsyncMock(side_effect=process))
        scheduler = ScrapeScheduler(store, worker, config=ScheduleConfig(recovery_interval=0.02),
                                    clock=lambda: now, scheduler_factory=Mock())
        await scheduler.start()
        try:
            await asyncio.wait_for(first_scan.wait(), 3)
            worker.run_pending.assert_not_awaited()
            now += timedelta(minutes=6)
            await asyncio.wait_for(called.wait(), 3)
            worker.run_pending.assert_awaited_once_with(key, FIRST)
        finally:
            await scheduler.shutdown()
        late = scheduled(sessions, add_target(sessions), FIRST + timedelta(hours=3, minutes=30))
        now = FIRST + timedelta(hours=4)
        assert await scheduler._recovery.scan(now) == set()
        with sessions() as db:
            assert db.get(ScrapeRun, late).status == "SKIPPED"

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["fetch", "extract", "persist"])
def test_cancel_during_collection_or_commit(phase):
    from threading import Event

    async def scenario():
        started = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        key, token = uuid4(), uuid4()
        target = ScrapeTarget(id=uuid4(), website_url="https://example.org/fund")
        store = Mock(spec=ScrapePersistence)
        store.lease_seconds = 120
        store.claim_pending.return_value = RunClaim(target, token)
        price = NAVResult(fund_name="A", observation_date=DAY, closing_nav=Decimal("10"),
                          scraped_at=FIRST, source_name="Test", source_identifier="1")

        async def fetch(url):
            if phase == "fetch":
                started.set()
                await asyncio.Event().wait()
            return "mock"

        class Provider:
            async def collect(self, *, website_url, fetcher):
                await fetcher.fetch_json(website_url)
                if phase == "extract":
                    started.set()
                    await asyncio.Event().wait()
                return NAVBatch(observations=(price,), response_code=200)

        def persist(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)
            return "SUCCESS"

        store.save_results.side_effect = persist
        registry = AdapterRegistry()
        registry.register(target.website_url, Provider())
        worker = ScrapeWorker(Mock(fetch_json=AsyncMock(side_effect=fetch)), registry, store)
        task = asyncio.create_task(worker.run_pending(key, FIRST))
        try:
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        if phase == "persist":
            store.fail_attempt.assert_not_called()
            assert store.save_results.call_args.kwargs["token"] == token
        else:
            store.save_results.assert_not_called()
            assert store.fail_attempt.call_args.args[:2] == (key, token)

    asyncio.run(scenario())


def test_monitoring_rejects_sensitive_worker_label_and_survives_sink_failure():
    with patch("app.scraping.monitoring.logger.info") as log:
        event = RecoveryEvent("claimed", worker_id="https://example.org/?key=secret")
        event.emit()
        assert "secret" not in str(log.call_args)
        log.side_effect = RuntimeError("logging unavailable")
        event.emit()


def test_failed_admission_can_be_retried_and_cas_remains_independent():
    from app.scheduler import DailyCASScheduler

    async def scenario():
        key = uuid4()
        store = Mock(pending_ids=Mock(side_effect=[[key], [key], []]))
        scheduler, _ = make_service(store, Mock())
        with patch.object(DailyCASScheduler, "start") as cas_start:
            with patch.object(scheduler._queue, "put", side_effect=RuntimeError("rejected")):
                with pytest.raises(RuntimeError, match="rejected"):
                    await scheduler._dispatch(FIRST)
            await scheduler._dispatch(FIRST)
            assert scheduler._queue.get_nowait() == (key, FIRST)
            scheduler._queue.task_done()
            cas_start.assert_not_called()

    asyncio.run(scenario())


def test_renewal_behind_successful_commit_does_not_discard_result():
    from threading import Event

    async def scenario():
        saving, renewed = Event(), Event()
        store = Mock(spec=ScrapePersistence)
        store.lease_seconds = 120
        key, token = uuid4(), uuid4()
        target = ScrapeTarget(id=uuid4(), website_url="https://example.org/nav")
        store.claim_pending.return_value = RunClaim(target, token)
        price = NAVResult(fund_name="A", observation_date=DAY, closing_nav=Decimal("10"),
                          scraped_at=FIRST, source_name="Test", source_identifier="1")

        class Provider:
            async def collect(self, **kwargs):
                return NAVBatch(observations=(price,), response_code=200)

        def commit(*args, **kwargs):
            saving.set()
            assert renewed.wait(3)
            return "SUCCESS"

        def renew(run_id, owner):
            assert (run_id, owner) == (key, token)
            assert saving.wait(3)
            renewed.set()
            raise RunStateError("Already completed")

        store.save_results.side_effect = commit
        store.renew_lease.side_effect = renew
        registry = AdapterRegistry()
        registry.register(target.website_url, Provider())
        worker = ScrapeWorker(Mock(), registry, store, heartbeat_seconds=0.01)
        assert await worker.run_pending(key, FIRST) == RunResult(key, "SUCCESS", 200, 1)
        store.fail_attempt.assert_not_called()

    asyncio.run(scenario())


def test_legacy_and_manual_rows_are_outside_scheduler(storage, monkeypatch):
    store, sessions = storage
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: SECOND)
    manual = store.create_run(add_target(sessions), FIRST)
    legacy, running = uuid4(), uuid4()
    target_id = add_target(sessions)
    with sessions.begin() as db:
        db.add(ScrapeRun(id=legacy, target_id=target_id, scheduled_at=FIRST, execution_origin="LEGACY"))
        db.add(ScrapeRun(id=running, target_id=target_id, scheduled_at=SECOND,
                         execution_origin="LEGACY", status="RUNNING"))
    assert store.pending_ids(FIRST, None, 10) == []
    assert store.expire_pending(SECOND) == store.recover_expired_leases() == 0
    for key in (legacy, manual):
        with pytest.raises(RunStateError):
            store.claim_pending(key, FIRST)
    with pytest.raises(RunStateError):
        store.start_run(legacy)
    store.start_run(manual)
    store.record_failure(manual, "Direct execution")


def test_retry_exhaustion_and_backlog_attribution(storage, monkeypatch):
    from app.scraping.retry_policy import JobRetryPolicy
    _, sessions = storage
    store = ScrapePersistence(sessions, policy=JobRetryPolicy(max_retries=1, sample=lambda: 0))
    target_id = add_target(sessions)
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    key = scheduled(sessions, target_id, FIRST)
    for expected in ("PENDING", "FAILED"):
        claim = store.claim_pending(key, FIRST)
        assert store.fail_attempt(key, claim.token, Failure(Category.SERVER, True), "503") == expected
        now += timedelta(minutes=2)
    now = SECOND
    other = scheduled(sessions, target_id, SECOND)
    claim = store.claim_pending(other, SECOND)
    store.fail_attempt(other, claim.token, Failure(Category.SERVER, True), "503")
    now += timedelta(minutes=26)
    assert store.expire_pending(FIRST) == 1
    with sessions() as db:
        assert db.get(ScrapeRun, other).status == "FAILED"
        assert db.get(ScrapeTarget, target_id).consecutive_failures == 1


def test_older_success_cannot_clear_new_suspension(storage, monkeypatch):
    from app.scraping.models import NAVObservation
    _, sessions = storage
    NAVObservation.__table__.create(sessions.kw["bind"])
    store = ScrapePersistence(sessions, circuit=CircuitPolicy(threshold=1))
    target_id = add_target(sessions)
    now = SECOND
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    older = scheduled(sessions, target_id, FIRST)
    newer = scheduled(sessions, target_id, SECOND)
    a = store.claim_pending(older, FIRST)
    b = store.claim_pending(newer, SECOND)
    now += timedelta(seconds=1)
    store.fail_attempt(newer, b.token, Failure(Category.INVALID), "Invalid value")
    price = NAVResult(fund_name="A", observation_date=DAY, closing_nav=Decimal("10"),
                      scraped_at=FIRST, source_name="Test", source_identifier="1")
    store.save_results(older, [price], token=a.token)
    future = scheduled(sessions, target_id, now)
    assert store.pending_ids(now, None, 10) == []
    assert store.skip_suspended() == 1
    with sessions() as db:
        assert db.get(ScrapeRun, future).status == "SKIPPED"
        assert db.get(ScrapeTarget, target_id).consecutive_failures == 1


def test_expiration_during_final_batch_rolls_back(storage, monkeypatch):
    from sqlalchemy import event
    from app.scraping.models import NAVObservation
    _, sessions = storage
    engine = sessions.kw["bind"]
    NAVObservation.__table__.create(engine)
    store = ScrapePersistence(sessions, finalization_seconds=10, batch_size=1)
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    key = scheduled(sessions, add_target(sessions), FIRST)
    claim = store.claim_pending(key, FIRST)
    price = NAVResult(fund_name="A", observation_date=DAY, closing_nav=Decimal("10"),
                      scraped_at=FIRST, source_name="Test", source_identifier="1")

    def advance(mapper, connection, row):
        nonlocal now
        now += timedelta(seconds=6)

    event.listen(NAVObservation, "after_insert", advance)
    try:
        with pytest.raises(RunStateError):
            store.save_results(key, [price, price], token=claim.token)
    finally:
        event.remove(NAVObservation, "after_insert", advance)
    assert store.get_nav_observations(key) == []
    with sessions() as db:
        assert db.get(ScrapeRun, key).status == "RUNNING"


def test_heartbeat_loss_aborts_fetch_without_stale_failure():
    async def scenario():
        store = Mock(spec=ScrapePersistence)
        store.lease_seconds = 120
        store.renew_lease.side_effect = RunStateError("Lease lost")
        target = ScrapeTarget(id=uuid4(), website_url="https://example.org/fund")
        store.claim_pending.return_value = RunClaim(target, uuid4())
        registry = AdapterRegistry()
        registry.register(target.website_url, object())
        async def blocked(*args):
            await asyncio.Event().wait()
        worker = ScrapeWorker(Mock(fetch=AsyncMock(side_effect=blocked)), registry, store,
                              heartbeat_seconds=0.01)
        with pytest.raises(RunStateError):
            await asyncio.wait_for(worker.run_pending(uuid4(), FIRST), 3)
        store.fail_attempt.assert_not_called()
        store.save_results.assert_not_called()
    asyncio.run(scenario())


@pytest.mark.parametrize("phase,reason,status", [
    ("fetch", None, "PENDING"),
    ("extract", Category.DEPLOYMENT_SHUTDOWN, "PENDING"),
    ("fetch", Category.ADMINISTRATIVE_CANCELLATION, "FAILED"),
    ("extract", Category.COLLECTION_WINDOW_EXPIRED, "FAILED"),
    ("persist", Category.DEPLOYMENT_SHUTDOWN, "SUCCESS"),
    ("replacement", Category.WORKER_INTERRUPTED, "RUNNING"),
    ("lost", Category.OWNERSHIP_LOST, "RUNNING"),
])
def test_interruption_durable_outcome(storage, monkeypatch, phase, reason, status):
    from threading import Event
    from app.scraping.models import NAVObservation

    store, sessions = storage
    NAVObservation.__table__.create(sessions.kw["bind"])
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    key = scheduled(sessions, add_target(sessions), FIRST)
    price = NAVResult(fund_name="A", observation_date=DAY, closing_nav=Decimal("10.25"),
                      scraped_at=FIRST, source_name="Test", source_identifier="1")

    async def scenario():
        nonlocal now
        entered = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()

        async def fetch(url):
            if phase in ("fetch", "replacement", "lost"):
                entered.set()
                await asyncio.Event().wait()

        class Provider:
            async def collect(self, *, website_url, fetcher):
                await fetcher.fetch_json(website_url)
                if phase == "extract":
                    entered.set()
                    await asyncio.Event().wait()
                return NAVBatch(observations=(price,), response_code=200)

        original = store.save_results

        def blocked_save(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return original(*args, **kwargs)

        if phase == "persist":
            monkeypatch.setattr(store, "save_results", blocked_save)
        registry = AdapterRegistry()
        with sessions() as db:
            registry.register(db.scalar(select(ScrapeTarget.website_url)), Provider())
        worker = ScrapeWorker(Mock(fetch_json=AsyncMock(side_effect=fetch)), registry, store)
        task = asyncio.create_task(worker.run_pending(key, FIRST))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            with sessions() as db:
                token = db.get(ScrapeRun, key).lease_token
            if phase == "replacement":
                now += timedelta(seconds=121)
                assert store.recover_expired_leases() == 1
                now += timedelta(seconds=76)
                replacement = store.claim_pending(key, FIRST)
                assert replacement.token != token
                token = replacement.token
            task.cancel(reason)
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return token

    token = asyncio.run(scenario())
    with sessions() as db:
        run = db.get(ScrapeRun, key)
        assert run.status == status
        assert run.scheduled_at.replace(tzinfo=UTC) == FIRST
        assert run.retry_count == int(phase == "replacement")
        assert run.lease_token == (token if status == "RUNNING" else None)
        assert (run.completed_at is not None) == (status in ("SUCCESS", "FAILED"))
        if status in ("FAILED", "PENDING"):
            assert run.failure_category == (reason or Category.WORKER_INTERRUPTED).value
            assert (run.next_retry_at is not None) == (status == "PENDING")
        if phase == "lost":
            assert run.failure_category is None
        assert db.scalar(select(ScrapeTarget.consecutive_failures)) == 0
    assert store.get_nav_observations(key) == ([price] if status == "SUCCESS" else [])


def test_sqlite_nav_round_trip_preserves_instants(storage):
    store, sessions = storage
    NAVObservation.__table__.create(sessions.kw["bind"])
    key = scheduled(sessions, add_target(sessions), FIRST)
    claim = store.claim_pending(key, FIRST)
    retrieved = FIRST + timedelta(seconds=12, microseconds=345678)
    updated = FIRST - timedelta(minutes=20)
    price = NAVResult(
        fund_name="A", observation_date=DAY, closing_nav=Decimal("10.25"),
        scraped_at=retrieved.astimezone(IST), source_name="Test", source_identifier="1",
        source_updated_at=updated.astimezone(timezone(timedelta(hours=-4))),
    )
    assert store.save_results(key, [price], token=claim.token) == "SUCCESS"
    saved, = store.get_nav_observations(key)
    assert saved.scraped_at == retrieved
    assert saved.source_updated_at == updated
    assert saved.scraped_at.utcoffset() == saved.source_updated_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize("offset,eligible", [(-1, True), (0, True), (1, False)])
def test_initial_freshness_under_claim_lock(storage, monkeypatch, offset, eligible):
    store, sessions = storage
    store.bind_schedule(ScheduleConfig(max_catch_up_minutes=10))
    key = scheduled(sessions, add_target(sessions), FIRST)
    assert store.pending_ids(FIRST, None, 1) == [key]
    now = FIRST + timedelta(minutes=10, microseconds=offset)
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    assert store.pending_ids(FIRST, None, 1) == ([key] if eligible else [])
    # Simulate a queue item admitted before the cutoff, without an expiry scan.
    owner = store.claim_pending(key, FIRST)
    assert (owner is not None) == eligible
    with sessions() as db:
        run = db.get(ScrapeRun, key)
        assert run.status == ("RUNNING" if eligible else "SKIPPED")
        assert (run.lease_token is not None) == eligible
        assert run.retry_count == 0


def test_late_first_claim_does_not_reset_deadline(storage, monkeypatch):
    store, sessions = storage
    now = FIRST + timedelta(minutes=35)
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    key = scheduled(sessions, add_target(sessions), FIRST)
    owner = store.claim_pending(key, FIRST)
    assert store.fail_attempt(key, owner.token, interruption(Category.WORKER_INTERRUPTED),
                              "Interrupted") == "FAILED"
    with sessions() as db:
        run = db.get(ScrapeRun, key)
        assert run.retry_deadline_at.replace(tzinfo=UTC) == FIRST + timedelta(minutes=25)
        assert run.retry_count == 0 and run.next_retry_at is None


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_retry_deadline_is_exclusive(storage, monkeypatch, offset):
    store, sessions = storage
    key = scheduled(sessions, add_target(sessions), FIRST)
    owner = store.claim_pending(key, FIRST)
    assert store.fail_attempt(key, owner.token, interruption(Category.DEPLOYMENT_SHUTDOWN),
                              "Stopping") == "PENDING"
    now = FIRST + timedelta(minutes=25, microseconds=offset)
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    assert store.pending_ids(FIRST, None, 1) == ([key] if offset < 0 else [])
    if offset < 0:
        assert store.claim_pending(key, FIRST).token != owner.token
    else:
        with pytest.raises(RunStateError):
            store.claim_pending(key, FIRST)
        assert store.expire_pending() == 1
    with sessions() as db:
        run = db.get(ScrapeRun, key)
        assert run.status == ("RUNNING" if offset < 0 else "FAILED")
        assert run.retry_count == int(offset < 0)
        assert run.next_retry_at is None


def test_repeated_interruption_consumes_only_claimed_retries(storage, monkeypatch):
    store, sessions = storage
    now = FIRST
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    key = scheduled(sessions, add_target(sessions), FIRST)
    tokens = set()
    for count, expected in enumerate(("PENDING", "PENDING", "FAILED")):
        claim = store.claim_pending(key, FIRST)
        assert claim.token not in tokens
        tokens.add(claim.token)
        if count == 1:
            now += timedelta(seconds=121)
            assert store.recover_expired_leases() == 1
        else:
            assert store.fail_attempt(key, claim.token, interruption(Category.WORKER_INTERRUPTED),
                                      "Interrupted") == expected
        with sessions() as db:
            run = db.scalars(select(ScrapeRun)).one()
            assert run.id == key and run.scheduled_at.replace(tzinfo=UTC) == FIRST
            assert run.status == expected and run.retry_count == count
            assert run.failure_category == "WORKER_INTERRUPTED"
            assert run.lease_token is None
            if expected == "PENDING":
                now = run.next_retry_at.replace(tzinfo=UTC)
            else:
                assert run.completed_at and run.next_retry_at is None
    assert store.due_retries() == []
    with pytest.raises(RunStateError):
        store.claim_pending(key, FIRST)


def test_collection_close_bounds_initial_and_retry_claims(storage, monkeypatch):
    store, sessions = storage
    store.bind_schedule(ScheduleConfig(end=time(17, 10)))
    initial = scheduled(sessions, add_target(sessions), FIRST)
    retry = scheduled(sessions, add_target(sessions), FIRST)
    claim = store.claim_pending(retry, FIRST)
    assert store.fail_attempt(retry, claim.token, interruption(Category.WORKER_INTERRUPTED),
                              "Interrupted") == "PENDING"
    now = FIRST + timedelta(minutes=10)
    monkeypatch.setattr("app.scraping.persistence._now", lambda session: now)
    assert store.pending_ids(FIRST, None, 10) == []
    assert store.claim_pending(initial, FIRST) is None
    assert store.claim_pending(retry, FIRST) == "FAILED"
    with sessions() as db:
        assert db.get(ScrapeRun, initial).status == "SKIPPED"
        run = db.get(ScrapeRun, retry)
        assert run.failure_category == "COLLECTION_WINDOW_EXPIRED"
        assert run.retry_deadline_at.replace(tzinfo=UTC) == now
        assert run.retry_count == 0 and run.next_retry_at is None
