"""Real PostgreSQL sessions. No server-side backend termination."""

import pytest

from app.scraping.scheduler_guard import OwnershipLost
from tests.scraping_pg_runtime_support import runtime


@runtime()
async def test_pg01_exclusive_ownership(h):
    owner = await h.acquire()
    with pytest.raises(RuntimeError, match="Another scraping scheduler"):
        await h.acquire()
    rejected = h.guards[-1]
    assert rejected._connection is not owner._connection
    assert h.backends[rejected._connection].pid != h.owner(owner).pid
    assert rejected._connection.closed
    await owner.verify()
    h.verify_owner(owner)
    await owner.close()
    await h.wait_unlocked()
    await h.acquire()


@runtime()
async def test_pg02_session_lock_survives_transaction_boundaries(h):
    guard = await h.acquire()
    identity = h.owner(guard)
    assert identity.pid != h.observer.info.backend_pid

    def inspect(rollback, *, _session):
        link = _session.connection()
        assert link is guard._link
        assert link.connection.dbapi_connection is guard._connection
        assert link.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() == identity.pid
        assert link.exec_driver_sql("SHOW transaction_isolation").scalar_one() == "read committed"
        assert h.verify_owner(guard) == identity
        if rollback:
            raise ValueError("forced rollback")

    await guard.admit(inspect, False)
    assert h.verify_owner(guard) == identity
    with pytest.raises(ValueError, match="forced rollback"):
        await guard.admit(inspect, True)
    await guard.verify()
    assert h.verify_owner(guard) == identity


@runtime()
async def test_pg06_original_session_loss_is_permanent(h):
    guard = await h.acquire()
    _, key = h.seed()
    await h.disconnect(guard)
    count = len(h.backends)
    for _ in range(2):
        with pytest.raises(OwnershipLost):
            await guard.admit(h.store.claim_pending, key, h.slot)
    assert guard.ownership_lost.is_set() and len(h.backends) == count
    with pytest.raises(RuntimeError):
        await guard.acquire()
    assert h.state(key).status == "PENDING"


@runtime()
async def test_pg10_former_cleanup_preserves_owner(h):
    former = await h.acquire()
    await h.disconnect(former)
    with pytest.raises(OwnershipLost):
        await former.verify()
    replacement = await h.acquire()
    await former.close()
    await former.close()
    await replacement.verify()
    h.verify_owner(replacement)
    with pytest.raises(RuntimeError, match="Another scraping scheduler"):
        await h.acquire()
