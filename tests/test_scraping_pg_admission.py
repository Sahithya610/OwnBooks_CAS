"""Scoped mutations and explicitly isolated database-wide recovery operations."""

from datetime import timedelta

import pytest

from app.scraping.persistence import RunStateError
from tests.scraping_pg_runtime_support import Level, runtime


@runtime(Level.GLOBAL_RECOVERY_SAFE)
async def test_pg03_slot_creation(h):
    guard = await h.acquire()
    target, _ = h.seed(pending=False)
    start = len(h.writes)
    assert await guard.admit(h.broad, h.store.prepare_slot, h.slot) == 1
    h.assert_admission(guard, start, "INSERT")
    assert await guard.admit(h.broad, h.store.prepare_slot, h.slot) == 0
    key, = h.runs
    assert h.runs[key] == (target, h.slot)
    assert h.state(key).status == "PENDING"


@runtime()
async def test_pg04_claim(h):
    guard = await h.acquire()
    _, key = h.seed()
    start = len(h.writes)
    owner = await guard.admit(h.store.claim_pending, key, h.slot)
    h.assert_admission(guard, start, "UPDATE")
    row = h.state(key)
    assert row.status == "RUNNING" and row.lease_token == owner.token
    assert row.scheduled_at == h.slot and row.retry_count == 0
    with pytest.raises(RunStateError):
        await guard.admit(h.store.claim_pending, key, h.slot)
    assert h.state(key).lease_token == owner.token


@runtime()
async def test_pg05a_scoped_lease_recovery(h):
    guard = await h.acquire()
    _, key = h.seed()
    await guard.admit(h.store.claim_pending, key, h.slot)
    h.expire(key)
    start = len(h.writes)
    assert await guard.admit(h.store.recover_expired_leases, run_id=key) == 1
    h.assert_admission(guard, start, "UPDATE")
    row = h.state(key)
    assert row.status == "PENDING" and row.next_retry_at and not row.lease_token
    assert await guard.admit(h.store.recover_expired_leases, run_id=key) == 0


@runtime(Level.GLOBAL_RECOVERY_SAFE)
async def test_pg05b_pending_expiration(h):
    guard = await h.acquire()
    _, key = h.seed(slot=h.slot - timedelta(hours=1))
    start = len(h.writes)
    assert await guard.admit(h.broad, h.store.expire_pending) == 1
    h.assert_admission(guard, start, "UPDATE")
    assert h.state(key).status == "SKIPPED"
    assert await guard.admit(h.broad, h.store.expire_pending) == 0


@runtime(Level.GLOBAL_RECOVERY_SAFE)
async def test_pg05c_suspension(h):
    guard = await h.acquire()
    _, key = h.seed(suspended=True)
    start = len(h.writes)
    assert await guard.admit(h.broad, h.store.skip_suspended) == 1
    h.assert_admission(guard, start, "UPDATE")
    assert h.state(key).status == "SKIPPED"
    assert await guard.admit(h.broad, h.store.skip_suspended) == 0


@runtime()
async def test_pg15_admission_contention(h):
    import asyncio
    from dataclasses import replace
    from time import monotonic
    from app.scraping.scheduler_guard import OwnershipLost

    config = replace(h.schedule, admission_timeout=1.0, ownership_check_interval=0.1,
                     ownership_check_timeout=2.5)
    guard = await h.acquire(config)
    _, key = h.seed()
    blocker = h.raw("blocker", readonly=False)
    pid = h.owner(guard).pid
    completed = []
    attempts = []
    _, release, hold_response = h.barrier()

    def claim(*, _session):
        attempts.append(1)
        try:
            return h.store.claim_pending(key, h.slot, _session=_session)
        finally:
            # PostgreSQL may cancel the statement milliseconds before the app
            # deadline. Keep the result unresolved until the caller fences it.
            hold_response()

    # Hold only our own row. Release on every exit, including assertion failures.
    with blocker.transaction(force_rollback=True):
        assert blocker.execute("SELECT id FROM public.scrape_runs WHERE id=%s FOR UPDATE",
                               (key,)).fetchone() == (key,)
        start = monotonic()
        operation = h.task(guard.admit(claim))
        monitor = h.task(guard.monitor())
        while not h.observer.execute("SELECT %s = ANY(pg_blocking_pids(%s))",
                                     (blocker.info.backend_pid, pid)).fetchone()[0]:
            assert monotonic() - start < config.admission_timeout and not operation.done()
            await asyncio.sleep(0.01)
        # A fence queued on the same executor can run only after driver completion.
        def settled():
            completed.append(monotonic() - start)
        fence = asyncio.get_running_loop().run_in_executor(guard._executor, settled)
        try:
            await asyncio.wait_for(guard.ownership_lost.wait(), 3)
            elapsed = monotonic() - start
            assert config.admission_timeout * 0.95 <= elapsed < config.ownership_check_timeout
            assert not fence.done() and not guard.is_owned
        finally:
            release.set()
    await asyncio.wait_for(fence, 5)
    with pytest.raises(OwnershipLost):
        await operation
    with pytest.raises(OwnershipLost):
        await asyncio.wait_for(monitor, config.ownership_check_timeout)
    with pytest.raises(OwnershipLost):
        await guard.admit(claim)
    print(f"Application loss signal {elapsed:.3f}s, executor settled by {completed[0]:.3f}s")
    assert attempts == [1] and completed[0] >= elapsed
    row = h.state(key)
    assert row.status == "PENDING" and row.lease_token is None and row.retry_count == 0
