"""Offline lifecycle and queue races. Run with --noconftest."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.scraping import run_scheduler
from app.scraping.recovery import RecoveryManager
from app.scraping.retry_policy import Category
from app.scraping.scheduler import ScheduleConfig, SchedulerTaskFailed, ScrapeScheduler, ShutdownReason
from app.scraping.scheduler_guard import AdmissionClosed, OwnershipLost
from app.scraping.worker import RunResult

SLOT = datetime(2026, 12, 28, 11, 30, tzinfo=timezone.utc)


class Guard:
    def __init__(self):
        self.ownership_lost = asyncio.Event()
        self.closed = asyncio.Event()
        self.accepting = True
        self.operations = []

    @property
    def is_owned(self):
        return not self.ownership_lost.is_set() and not self.closed.is_set()

    def close_admission(self):
        self.accepting = False

    def mark_lost(self):
        self.close_admission()
        self.ownership_lost.set()

    async def monitor(self):
        await self.closed.wait()

    async def close(self):
        self.closed.set()

    async def admit(self, operation, *args, **kwargs):
        if not self.is_owned:
            raise OwnershipLost()
        if not self.accepting:
            raise AdmissionClosed()
        self.operations.append(operation)
        return operation(*args, **kwargs)


def service(monkeypatch, *, consumers=2):
    guard = Guard()
    store = Mock()
    store.due_retries.return_value = []
    store.pending_ids.return_value = []
    store.prepare_slot.return_value = 0
    worker = Mock(run_pending=AsyncMock())
    backend = Mock()
    scheduler = ScrapeScheduler(
        store, worker, config=ScheduleConfig(worker_count=consumers, queue_capacity=1),
        clock=lambda: SLOT, scheduler_factory=Mock(return_value=backend),
    )
    monkeypatch.setattr(run_scheduler, "_acquire_guard", AsyncMock(return_value=guard))
    monkeypatch.setattr(run_scheduler, "get_scraping_database", Mock(return_value=Mock()))
    return scheduler, guard, store, worker, backend


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 5))


@pytest.mark.parametrize("role,exit_kind", [
    ("_produce", "raise"), ("_produce", "return"),
    ("_feed", "raise"), ("_feed", "return"),
    ("_consume", "raise"), ("_consume", "cancel"),
])
def test_task_exit_reaches_service(monkeypatch, role, exit_kind):
    async def scenario():
        scheduler, guard, _, _, backend = service(monkeypatch)

        async def exit_task():
            if exit_kind == "raise":
                raise ValueError("critical")
            if exit_kind == "cancel":
                raise asyncio.CancelledError

        monkeypatch.setattr(scheduler, role, exit_task)
        with pytest.raises(SchedulerTaskFailed) as failure:
            await run_scheduler.serve(scheduler, asyncio.Event())
        if exit_kind == "raise":
            assert isinstance(failure.value.__cause__, ValueError)
        assert scheduler._reason == ShutdownReason.INTERNAL_TASK_FAILURE
        assert not guard.accepting and guard.closed.is_set()
        assert all(task.done() for task in scheduler._tasks)
        await scheduler.shutdown()
        backend.shutdown.assert_called_once()

    run(scenario())


def test_all_consumers_return_together(monkeypatch):
    async def scenario():
        scheduler, _, _, _, backend = service(monkeypatch)
        ready, release = asyncio.Event(), asyncio.Event()
        entered = []

        async def consume():
            entered.append(asyncio.current_task())
            if len(entered) == 2:
                ready.set()
            await release.wait()

        monkeypatch.setattr(scheduler, "_consume", consume)
        task = asyncio.create_task(run_scheduler.serve(scheduler, asyncio.Event()))
        await ready.wait()
        release.set()
        with pytest.raises(SchedulerTaskFailed, match="consumer"):
            await task
        assert all(t.done() for t in entered)
        backend.shutdown.assert_called_once()

    run(scenario())


def test_partial_start_preserves_error_and_cleans_children(monkeypatch):
    async def scenario():
        scheduler, guard, _, _, backend = service(monkeypatch)
        original = scheduler._spawn

        def spawn(role, name, coro):
            if role == "consumer":
                coro.close()
                raise LookupError("startup")
            original(role, name, coro)

        monkeypatch.setattr(scheduler, "_spawn", spawn)
        with pytest.raises(LookupError, match="startup"):
            await run_scheduler.serve(scheduler, asyncio.Event())
        assert guard.closed.is_set()
        assert len(scheduler._tasks) == 2 and all(t.done() for t in scheduler._tasks)
        backend.shutdown.assert_called_once()

    run(scenario())


@pytest.mark.parametrize("loss", [True, False])
def test_recovery_checkpoints(monkeypatch, loss):
    async def scenario():
        scheduler, guard, store, _, _ = service(monkeypatch)
        scheduler.bind_guard(guard, asyncio.Event())
        scheduler._running = True

        def recover(*args):
            if loss:
                guard.mark_lost()
            raise ValueError("housekeeping")

        store.recover_expired_leases.side_effect = recover
        if loss:
            with pytest.raises(OwnershipLost):
                await scheduler._recovery.scan(SLOT)
            store.expire_pending.assert_not_called()
            store.due_retries.assert_not_called()
        else:
            assert SLOT in await scheduler._recovery.scan(SLOT)
            assert guard.operations == [
                store.recover_expired_leases, store.expire_pending, store.skip_suspended,
            ]
        store.recover_expired_leases.side_effect = OwnershipLost()
        with pytest.raises(OwnershipLost):
            await RecoveryManager(store, scheduler.config).scan(SLOT)

    run(scenario())


@pytest.mark.parametrize("reason", [ShutdownReason.DEPLOYMENT_SHUTDOWN, ShutdownReason.OWNERSHIP_LOST])
def test_blocked_feeder_and_capacity_release(monkeypatch, reason):
    async def scenario():
        scheduler, guard, store, worker, _ = service(monkeypatch)
        scheduler.bind_guard(guard, asyncio.Event())
        scheduler._running = True
        key = uuid4()
        store.pending_ids.return_value = [key]
        scheduler._queue.put_nowait((uuid4(), SLOT))
        waiting = asyncio.Event()
        original = scheduler._capacity.wait

        async def wait():
            waiting.set()
            await original()

        monkeypatch.setattr(scheduler._capacity, "wait", wait)
        feeder = asyncio.create_task(scheduler._dispatch(SLOT))
        await waiting.wait()
        assert key in scheduler._active
        scheduler.request_stop(reason)
        scheduler._queue.get_nowait()
        scheduler._queue.task_done()
        with pytest.raises((AdmissionClosed, OwnershipLost)):
            await feeder
        await scheduler.shutdown()
        await scheduler._queue.join()
        assert scheduler._queue.empty() and not scheduler._active
        worker.run_pending.assert_not_called()

    run(scenario())


@pytest.mark.parametrize("stage", ["discovery", "dequeue"])
def test_loss_prevents_claim(monkeypatch, stage):
    async def scenario():
        scheduler, guard, store, worker, _ = service(monkeypatch)
        scheduler.bind_guard(guard, asyncio.Event())
        scheduler._running = True
        if stage == "discovery":
            loop = asyncio.get_running_loop()

            def discover(*args):
                loop.call_soon_threadsafe(guard.mark_lost)
                return [uuid4()]

            store.pending_ids.side_effect = discover
            with pytest.raises(OwnershipLost):
                await scheduler._dispatch(SLOT)
        else:
            scheduler._queue.put_nowait((uuid4(), SLOT))
            original = scheduler._queue.get

            async def dequeue():
                item = await original()
                guard.mark_lost()
                return item

            monkeypatch.setattr(scheduler._queue, "get", dequeue)
            with pytest.raises(OwnershipLost):
                await scheduler._consume()
        worker.run_pending.assert_not_called()
        await scheduler._queue.join()

    run(scenario())


def test_loss_during_graceful_drain_escalates(monkeypatch):
    async def scenario():
        scheduler, guard, store, worker, backend = service(monkeypatch, consumers=1)
        stop, started, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
        keys = [uuid4(), uuid4()]
        store.pending_ids.side_effect = [[keys[0]], [keys[1]], []]
        backend.shutdown.side_effect = lambda **kw: draining.set()
        cancellations = []

        async def execute(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                cancellations.append(exc.args[0])
                raise

        worker.run_pending.side_effect = execute
        task = asyncio.create_task(run_scheduler.serve(scheduler, stop))
        await started.wait()
        stop.set()
        await draining.wait()
        assert not guard.accepting and not guard.closed.is_set()
        guard.mark_lost()
        with pytest.raises(OwnershipLost):
            await task
        assert cancellations == [Category.OWNERSHIP_LOST]
        worker.run_pending.assert_awaited_once_with(keys[0], SLOT)
        await scheduler._queue.join()
        assert not scheduler._active and guard.closed.is_set()

    run(scenario())


def test_job_failure_is_isolated_and_expected_shutdown_is_clean(monkeypatch):
    async def scenario():
        scheduler, guard, store, worker, backend = service(monkeypatch, consumers=1)
        stop = asyncio.Event()
        keys = [uuid4(), uuid4()]
        store.pending_ids.side_effect = [[keys[0]], [keys[1]], []]

        async def execute(key, slot):
            if key == keys[0]:
                raise ValueError("one website")
            stop.set()
            return RunResult(key, "SUCCESS", 200, 1)

        worker.run_pending.side_effect = execute
        await run_scheduler.serve(scheduler, stop)
        await asyncio.gather(scheduler.shutdown(), scheduler.shutdown())
        assert worker.run_pending.await_count == 2
        assert scheduler._failure is None and guard.closed.is_set()
        assert store.prepare_slot in guard.operations
        backend.shutdown.assert_called_once()
        await scheduler._queue.join()

    run(scenario())


@pytest.mark.parametrize("phase", ["claim", "fetch", "extract", "persist", "window"])
def test_worker_loss_preserves_fenced_work(phase):
    from decimal import Decimal
    from threading import Event

    from app.scraping.adapters import NAVBatch, NAVResult
    from app.scraping.persistence import RunClaim
    from app.scraping.worker import ScrapeWorker

    async def scenario():
        guard, key, token = Guard(), uuid4(), uuid4()
        loop = asyncio.get_running_loop()
        entered, resume = asyncio.Event(), asyncio.Event()
        release, saved = Event(), Event()
        provider = Mock()
        store = Mock(lease_seconds=120)
        store.claim_pending.return_value = RunClaim(Mock(website_url="https://example.org"), token)

        async def block():
            entered.set()
            await resume.wait()

        original = guard.admit

        async def admit(operation, *args, **kwargs):
            claim = await original(operation, *args, **kwargs)
            if phase == "claim":
                await block()
            return claim

        guard.admit = admit

        async def fetch(url):
            if phase in ("fetch", "window"):
                await block()

        async def collect(*, website_url, fetcher):
            await fetcher.fetch_json(website_url)
            if phase == "extract":
                await block()
            price = NAVResult(fund_name="A", observation_date=SLOT.date(),
                              closing_nav=Decimal("9.99"), scraped_at=SLOT,
                              source_name="example", source_identifier="1")
            return NAVBatch(observations=(price,), response_code=200)

        def save(*args, **kwargs):
            assert kwargs["token"] == token
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
            saved.set()
            return "SUCCESS"

        store.save_results.side_effect = save
        provider.collect = collect
        registry = Mock()
        registry.for_target.return_value = provider
        worker = ScrapeWorker(Mock(fetch_json=AsyncMock(side_effect=fetch)), registry, store)
        worker.bind_guard(guard)
        task = asyncio.create_task(worker.run_pending(key, SLOT))
        try:
            await entered.wait()
            guard.mark_lost()
            task.cancel(Category.COLLECTION_WINDOW_EXPIRED if phase == "window" else Category.OWNERSHIP_LOST)
        finally:
            resume.set()
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert guard.operations == [store.claim_pending]
        assert saved.is_set() == (phase == "persist")
        store.fail_attempt.assert_not_called()
        store.record_failure.assert_not_called()

    run(scenario())


def test_heartbeat_does_not_enter_guard():
    from app.scraping.persistence import RunStateError
    from app.scraping.worker import ScrapeWorker

    async def scenario():
        guard, key, token = Guard(), uuid4(), uuid4()
        store = Mock(lease_seconds=120)
        store.renew_lease.side_effect = RunStateError("replaced")
        worker = ScrapeWorker(Mock(), Mock(), store, heartbeat_seconds=0.001)
        worker.bind_guard(guard)
        with pytest.raises(RunStateError, match="replaced"):
            await worker._heartbeat(key, token)
        store.renew_lease.assert_called_once_with(key, token)
        assert not guard.operations
        store.fail_attempt.assert_not_called()

    run(scenario())
