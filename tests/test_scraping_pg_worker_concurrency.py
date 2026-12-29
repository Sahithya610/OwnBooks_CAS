"""Real lease and worker transactions, synthetic provider, no HTTP transport."""

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from app.scraping.adapters.base import ExtractionResult, NAVBatch, NAVResult
from app.scraping.adapters.registry import AdapterRegistry
from app.scraping.models import NAVObservation, ScrapeRun
from app.scraping.persistence import RunStateError, ScrapePersistence
from app.scraping.retry_policy import Category, Failure
from app.scraping.scheduler_guard import OwnershipLost
from app.scraping.worker import ScrapeWorker
from tests.scraping_pg_runtime_support import Level, runtime


def price(h):
    return NAVResult(fund_name="Synthetic NAV", observation_date=h.slot.date(),
                     closing_nav=Decimal("7.1234567890"), scraped_at=h.now,
                     source_name="offline", source_identifier=h.tag)


@runtime()
async def test_pg11_worker_renewal(h):
    guard = await h.acquire()
    _, key = h.seed()
    claim = await guard.admit(h.store.claim_pending, key, h.slot)
    before = h.state(key)
    start = len(h.writes)
    await asyncio.to_thread(h.store.renew_lease, key, claim.token)
    after = h.state(key)
    assert after.last_heartbeat_at > before.last_heartbeat_at
    assert after.lease_expires_at > before.lease_expires_at and after.lease_token == claim.token
    assert len(h.writes[start:]) == 1
    assert h.writes[start][2] in h.workers - {h.verify_owner(guard).pid}
    await guard.verify()
    await guard.close()
    await h.wait_unlocked()
    replacement = await h.acquire()
    await asyncio.to_thread(h.store.renew_lease, key, claim.token)
    renewed = h.state(key)
    assert renewed.last_heartbeat_at > after.last_heartbeat_at
    assert renewed.lease_token == claim.token and renewed.status == "RUNNING"
    h.verify_owner(replacement)


async def worker_overlap(h, *, rollback=False, terminate=False):
    guard = await h.acquire()
    target, key = h.seed()
    nav = price(h)
    arrived, release, pause = h.barrier()
    flushed = []

    class Synthetic:
        async def collect(self, *, website_url, fetcher):
            assert website_url == h.targets[target]
            return NAVBatch(observations=(nav, nav), response_code=200)

    def after_flush(session, context):
        if any(isinstance(row, NAVObservation) and row.scrape_run_id == key for row in session.new):
            pid = session.connection().connection.driver_connection.info.backend_pid
            flushed.append(pid)
            if len(flushed) == 1:
                pause()
            elif rollback:
                raise ValueError("controlled later batch rollback")

    h.listen(h.db.sessions, "after_flush", after_flush)
    registry = AdapterRegistry()
    registry.register(h.targets[target], Synthetic())
    worker = ScrapeWorker(None, registry, h.store)
    worker.bind_guard(guard)
    task = h.task(worker.run_pending(key, h.slot))
    try:
        await asyncio.wait_for(arrived.wait(), 8)
        assert flushed[0] in h.workers - {h.owner(guard).pid}
        assert h.state(key).status == "RUNNING"
        assert h.store.get_nav_observations(key) == []
        if terminate:
            h.terminate(guard)
        else:
            await h.disconnect(guard)
        with pytest.raises(OwnershipLost):
            await guard.verify()
        replacement = await h.acquire()
    finally:
        release.set()
    if rollback:
        with pytest.raises(OwnershipLost):
            await task
        assert h.state(key).status == "RUNNING"
        assert h.store.get_nav_observations(key) == []
    else:
        assert (await task).status == "SUCCESS"
        assert h.state(key).status == "SUCCESS"
        assert h.store.get_nav_observations(key) == [nav, nav]
    assert len(flushed) == 2 and len(set(flushed)) == 1
    h.verify_owner(replacement)


@runtime()
async def test_pg12_worker_commit(h):
    await worker_overlap(h)


@runtime()
async def test_pg12_worker_partial_rollback(h):
    await worker_overlap(h, rollback=True)


@runtime(Level.BACKEND_TERMINATION_SAFE)
async def test_pg12_terminate_guard_during_worker_commit(h):
    await worker_overlap(h, terminate=True)


@runtime()
async def test_pg13_replaced_lease(h):
    guard = await h.acquire()
    _, key = h.seed()
    stale = await guard.admit(h.store.claim_pending, key, h.slot)
    h.expire(key)
    assert await guard.admit(h.store.recover_expired_leases, run_id=key) == 1
    with h.db.sessions.begin() as db:
        row = db.get(ScrapeRun, key, with_for_update=True)
        row.next_retry_at = h.slot - timedelta(seconds=1)
    owner = await guard.admit(h.store.claim_pending, key, h.slot)
    assert owner.token != stale.token
    nav = price(h)
    units = ExtractionResult(fund_name="Synthetic", observation_date=h.slot.date(), closing_units="1.25")

    def reject():
        for item in (nav, units):
            with pytest.raises(RunStateError):
                h.store.save_results(key, [item], token=stale.token)
        with pytest.raises(RunStateError):
            h.store.renew_lease(key, stale.token)
        with pytest.raises(RunStateError):
            h.store.fail_attempt(key, stale.token, Failure(Category.INVALID), "stale")

    reject()
    assert h.state(key).lease_token == owner.token
    assert h.store.save_results(key, [nav], token=owner.token) == "SUCCESS"
    reject()
    assert h.state(key).status == "SUCCESS"
    assert h.store.get_nav_observations(key) == [nav]
    assert h.store.get_observations(key) == []


@runtime()
async def test_pg14_worker_top_level_commit_ack(h):
    guard = await h.acquire()
    _, key = h.seed()
    claim = await guard.admit(h.store.claim_pending, key, h.slot)
    sessions = []
    committed = []

    def factory():
        session = h.db.sessions()
        sessions.append(session)
        if len(sessions) == 2:
            def lose_reply(db):
                assert not db.in_nested_transaction()
                committed.append(h.observer.execute(
                    "SELECT status FROM public.scrape_runs WHERE id=%s", (key,)
                ).fetchone())
                raise ConnectionError("injected after top-level commit")
            h.listen(session, "after_commit", lose_reply)
        return session

    service = ScrapePersistence(factory, schedule=h.schedule)
    nav = price(h)
    assert service.save_results(key, [nav, nav], token=claim.token) == "SUCCESS"
    assert committed == [("SUCCESS",)] and len(sessions) == 3
    assert sessions[2] is not sessions[1]
    assert h.store.get_nav_observations(key) == [nav, nav]
    assert h.state(key).error_message is None
    h.verify_owner(guard)
