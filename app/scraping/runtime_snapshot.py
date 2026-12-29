"""Optional, local, best-effort telemetry. No connections, probes or admission calls."""

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from app.scraping.monitoring import ProcessEvents, RecoveryEvent
from app.scraping.monitoring_schemas import Scheduler, Snapshot
from app.scraping.settings import ScrapingSettings

MAX_BYTES = 4 * 1024 * 1024
STALE = timedelta(seconds=20)
LIVE = {"RUNNING", "STOPPING"}


def snapshot_path() -> Path | None:
    """An operator-owned private directory shared by the launcher and read-only API."""
    location = os.getenv("SCRAPING_MONITOR_DIR")
    if not location:
        return None
    root = Path(location)
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("Missing private telemetry directory")
    config = ScrapingSettings.load_runtime()
    binding = (config.environment, config.url.host, config.url.port, config.expected)
    key = sha256(repr(binding).encode()).hexdigest()[:24]
    return root / f"scraping-{key}.json"


def load_snapshot(path: Path, now: datetime) -> Snapshot:
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Telemetry exceeds size budget")
    result = Snapshot.model_validate_json(data)
    state = result.scheduler
    if state.sampled_at is None or state.sampled_at > now + timedelta(seconds=2):
        raise ValueError("Invalid snapshot time")
    if state.state in LIVE and (
        now - state.sampled_at > STALE or
        (state.state == "RUNNING" and (state.last_verified_at is None or
                                      now - state.last_verified_at > STALE))
    ):
        return Snapshot(scheduler=Scheduler(
            state="UNRESPONSIVE", scheduler_id=state.scheduler_id, sampled_at=state.sampled_at,
            started_at=state.started_at, last_verified_at=state.last_verified_at,
            last_slot=state.last_slot, last_recovery_scan=state.last_recovery_scan,
        ))
    return result


def read_snapshot(now: datetime) -> Snapshot:
    try:
        path = snapshot_path()
        if path:
            if not path.exists():
                return Snapshot(scheduler=Scheduler(state="NOT_STARTED"))
            return load_snapshot(path, now)
    except Exception:
        pass
    return Snapshot(scheduler=Scheduler())


def publish(path: Path, sample: Snapshot) -> None:
    """Atomic replacement. Avoid replacing a newer scheduler's already published sample."""
    if path.exists():
        try:
            previous = load_snapshot(path, datetime.now(timezone.utc)).scheduler
            if previous.started_at and previous.started_at > sample.scheduler.started_at:
                return
        except ValueError:
            pass
    data = sample.model_dump_json().encode()
    if len(data) > MAX_BYTES:
        raise ValueError("Telemetry exceeds size budget")
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class RuntimeMonitor:
    """Sample loop-owned state on the event loop. File IO runs outside the loop."""

    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.events = ProcessEvents(uuid4())
        self.started_at = datetime.now(timezone.utc)
        self.finished = asyncio.Event()
        self.warned = False

    def sample(self, now: datetime, *, final: bool = False, failed: bool = False) -> Snapshot:
        s = self.scheduler
        guard = s._guard
        lost = s._lost.is_set() or guard.ownership_lost.is_set()
        consumers = [t for t, role in s._tasks.items() if role == "consumer"]
        active = sum(not t.done() for t in consumers)
        busy = len(s._busy)
        if lost:
            state = "OWNERSHIP_LOST"
        elif failed or s._failure:
            state = "UNEXPECTED_TERMINATION"
        elif final:
            state = "STOPPED"
        elif s._stopping:
            state = "STOPPING"
        else:
            state = "RUNNING"
        slots = (*s.config.today(now), *s.config.today(now + timedelta(days=1)))
        queued = s._queue.qsize()
        owned = not final and not lost and guard.is_owned
        summary = Scheduler(
            state=state, started_at=self.started_at, sampled_at=now,
            scheduler_id=self.events.scheduler_id, owned=owned,
            backend_pid=guard.owned_pid if owned else None,
            last_verified_at=guard.last_verified_at, last_recovery_scan=s.last_recovery_scan,
            recovery_interval=s.config.recovery_interval, recovery_healthy=s._recovery.last_scan_ok,
            last_slot=s.last_slot, next_slot=next((x for x in slots if x > now), None) if owned and s._running else None,
            queue_capacity=s.config.queue_capacity, queue_size=queued,
            queue_utilization_percent=round(100 * queued / s.config.queue_capacity, 2),
            active_consumers=active, busy_workers=busy, idle_workers=max(0, active - busy),
            worker_id=s._worker.monitoring_id if owned else None,
            configured_workers=s.config.worker_count, unexpected_consumer_exits=s.unexpected_consumer_exits,
            shutdown_reason=s._reason, heartbeat_seconds=s.config.heartbeat_seconds,
            lease_seconds=s.config.lease_seconds,
        )
        with self.events.lock:
            activity = self.events.activity.model_copy()
        providers = s.coordinator.snapshot() if s.coordinator is not None and state == "RUNNING" else None
        return Snapshot(scheduler=summary, activity=activity, providers=providers)

    async def write(self, **kwargs):
        try:
            if self.scheduler._guard is None:
                return
            sample = self.sample(datetime.now(timezone.utc), **kwargs)
            await asyncio.to_thread(self._write, sample)
        except Exception:
            if not self.warned:
                RecoveryEvent("telemetry_unavailable").emit(level=logging.WARNING)
                self.warned = True

    @staticmethod
    def _write(sample):
        path = snapshot_path()
        if path:
            publish(path, sample)

    async def observe(self):
        while not self.finished.is_set():
            if self.scheduler._running or self.scheduler._stopping:
                await self.write()
            try:
                await asyncio.wait_for(self.finished.wait(), timeout=5)
            except TimeoutError:
                pass
