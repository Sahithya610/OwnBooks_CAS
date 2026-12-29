"""Controlled fault injection. No scheduler service or external provider is started."""

import asyncio
from datetime import timedelta

import pytest

from app.scraping.scheduler_guard import OwnershipLost
from tests.scraping_pg_runtime_support import Level, runtime


async def interrupt_before_commit(h, *, slot):
    guard = await h.acquire()
    target, key = h.seed(pending=not slot)
    arrived, release, pause = h.barrier()
    calls = []

    def interruptible(*, _session):
        calls.append(1)
        if slot:
            h.broad(h.store.prepare_slot, h.slot, _session=_session)
        else:
            h.store.claim_pending(key, h.slot, _session=_session)
        _session.flush()
        pause()

    start = len(h.writes)
    attempt = h.task(guard.admit(interruptible))
    try:
        await asyncio.wait_for(arrived.wait(), 3)
        h.assert_admission(guard, start, "INSERT" if slot else "UPDATE")
        h.terminate(guard)
    finally:
        release.set()
    with pytest.raises(OwnershipLost):
        await attempt
    assert guard.ownership_lost.is_set()
    with pytest.raises(OwnershipLost):
        await guard.admit(interruptible)
    assert calls == [1]
    rows = h.observer.execute(
        "SELECT status,lease_token,retry_count FROM public.scrape_runs WHERE target_id=%s",
        (target,),
    ).fetchall()
    assert rows == ([] if slot else [("PENDING", None, 0)])
    replacement = await h.acquire()
    if not slot:
        owner = await replacement.admit(h.store.claim_pending, key, h.slot)
        assert h.state(key).lease_token == owner.token


@runtime(Level.BACKEND_TERMINATION_SAFE)
async def test_pg07_terminate_slot_before_commit(h):
    await interrupt_before_commit(h, slot=True)


@runtime(Level.BACKEND_TERMINATION_SAFE)
async def test_pg08_terminate_claim_before_commit(h):
    await interrupt_before_commit(h, slot=False)


@runtime(Level.BACKEND_TERMINATION_SAFE)
async def test_pg09_terminate_and_take_over_before_old_monitor(h):
    former = await h.acquire()
    _, key = h.seed()
    _, expired = h.seed(slot=h.slot - timedelta(seconds=5))
    prior = await former.admit(h.store.claim_pending, expired, h.slot - timedelta(seconds=5))
    h.expire(expired)
    old = h.owner(former)
    h.terminate(former)
    # No local loss flag or health probe yet. The old process can still read
    # through the real independent factory while B holds the actual lock.
    assert former.is_owned and h.state(key).status == "PENDING"
    replacement = await h.acquire()
    assert h.owner(replacement).pid != old.pid
    writes, connections = len(h.writes), len(h.backends)
    for op, args, kwargs in (
        (h.broad, (h.store.prepare_slot, h.slot + timedelta(seconds=1)), {}),
        (h.store.claim_pending, (key, h.slot), {}),
        (h.store.recover_expired_leases, (), {"run_id": expired}),
    ):
        with pytest.raises(OwnershipLost):
            await former.admit(op, *args, **kwargs)
        h.verify_owner(replacement)
    with pytest.raises(RuntimeError):
        await former.acquire()
    assert len(h.writes) == writes and len(h.backends) == connections
    assert h.state(key).status == "PENDING"
    assert h.state(expired).lease_token == prior.token
    assert await replacement.admit(h.store.recover_expired_leases, run_id=expired) == 1
    assert h.state(expired).status == "PENDING"
    owner = await replacement.admit(h.store.claim_pending, key, h.slot)
    assert h.state(key).lease_token == owner.token
    await former.close()
    await replacement.verify()
    h.verify_owner(replacement)


@runtime()
async def test_pg14_admission_commit_ack(h):
    guard = await h.acquire()
    _, key = h.seed()
    acknowledgements = []

    def lose_reply(session):
        if session.get_bind() is guard._link:
            assert not session.in_nested_transaction()
            acknowledgements.append(h.observer.execute(
                "SELECT status,lease_token FROM public.scrape_runs WHERE id=%s", (key,)
            ).fetchone())
            raise ConnectionError("injected after durable admission commit")

    h.listen(h.db.sessions, "after_commit", lose_reply)
    start = len(h.writes)
    with pytest.raises(OwnershipLost):
        await guard.admit(h.store.claim_pending, key, h.slot)
    with pytest.raises(OwnershipLost):
        await guard.admit(h.store.claim_pending, key, h.slot)
    assert len(h.writes) == start + 1
    row = h.state(key)
    assert acknowledgements == [("RUNNING", row.lease_token)]
    assert row.lease_token and row.retry_count == 0
    await guard.close()
    await h.wait_unlocked()
    replacement = await h.acquire()
    from app.scraping.persistence import RunStateError
    with pytest.raises(RunStateError):
        await replacement.admit(h.store.claim_pending, key, h.slot)
    assert h.state(key).lease_token == row.lease_token


@runtime()
async def test_pg16_ten_session_handovers(h):
    original_tasks = asyncio.all_tasks()
    current = await h.acquire()
    for i in range(10):
        former = current
        monitor = h.task(former.monitor())
        await former.verify()
        slot = h.slot - timedelta(seconds=i)
        _, key = h.seed(slot=slot)
        start = len(h.writes)
        claim = await former.admit(h.store.claim_pending, key, slot)
        h.assert_admission(former, start, "UPDATE")
        assert h.state(key).lease_token == claim.token
        await h.disconnect(former)
        current = await h.acquire()
        with pytest.raises(OwnershipLost):
            await former.admit(h.store.claim_pending, key, slot)
        with pytest.raises(OwnershipLost):
            await asyncio.wait_for(monitor, 5)
        await former.close()
        await asyncio.to_thread(former._executor.shutdown, wait=True)
        assert former._connection.closed and monitor.done()
        await current.verify()
        h.verify_owner(current)
    await current.close()
    await h.wait_unlocked()
    assert not [t for t in asyncio.all_tasks() - original_tasks if not t.done()]
