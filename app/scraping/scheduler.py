"""One asyncio scheduler and bounded dispatch queue per scraping process."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID
from zoneinfo import ZoneInfo

from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.scraping.persistence import CommitOutcomeUnknown, RunStateError, ScrapePersistence
from app.scraping.monitoring import RecoveryEvent
from app.scraping.recovery import RecoveryManager
from app.scraping.retry_policy import Category
from app.scraping.schedule_config import ScheduleConfig
from app.scraping.scheduler_guard import AdmissionClosed, OwnershipLost, SchedulerOwnershipGuard
from app.scraping.worker import ScrapeWorker


logger = logging.getLogger(__name__)
UTC = timezone.utc


class ShutdownReason(StrEnum):
    DEPLOYMENT_SHUTDOWN = "DEPLOYMENT_SHUTDOWN"
    INTERNAL_TASK_FAILURE = "INTERNAL_TASK_FAILURE"
    OWNERSHIP_LOST = "OWNERSHIP_LOST"


class SchedulerTaskFailed(RuntimeError):
    """A persistent scheduler task exited outside its shutdown protocol."""


class ScrapeScheduler:
    """Cron callbacks signal one producer. The database remains the durable queue."""

    def __init__(
        self, persistence: ScrapePersistence, worker: ScrapeWorker, *,
        config: ScheduleConfig = ScheduleConfig(),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        scheduler_factory=AsyncIOScheduler,
    ):
        self.config = config
        persistence.bind_schedule(config)
        self._store = persistence
        self._worker = worker
        self._clock = clock
        self._factory = scheduler_factory
        self._scheduler = None
        self._lifecycle = asyncio.Lock()
        self._scan = asyncio.Lock()
        self._queue: asyncio.Queue[tuple[UUID, datetime]] = asyncio.Queue(config.queue_capacity)
        self._wake = asyncio.Event()
        self._ready = asyncio.Event()
        self._slots: set[datetime] = set()
        self._active: set[UUID] = set()
        self._admitted: dict[UUID, float] = {}
        self._prepared: set[datetime] = set()
        self._recovery = RecoveryManager(persistence, config)
        self._guard: SchedulerOwnershipGuard | None = None
        self._stopping = False
        self._tasks: dict[asyncio.Task, str] = {}
        self._expected: set[asyncio.Task] = set()
        self._failure: SchedulerTaskFailed | None = None
        self._reason: ShutdownReason | None = None
        self._lost = asyncio.Event()
        self._halt = asyncio.Event()
        self._external_stop: asyncio.Event | None = None
        self._shutdown_task: asyncio.Task | None = None
        self._running = False
        self._capacity = asyncio.Event()
        self._busy: dict[asyncio.Task, asyncio.Task] = {}
        self.last_recovery_scan: datetime | None = None
        self.last_slot: datetime | None = None
        self.unexpected_consumer_exits = 0
        self.coordinator = None

    def _spawn(self, role, name, coroutine):
        try:
            task = asyncio.create_task(coroutine, name=name)
        except BaseException:
            coroutine.close()
            raise
        self._tasks[task] = role
        task.add_done_callback(self._task_done)

    def _task_done(self, task):
        error = None if task.cancelled() else task.exception()
        if isinstance(error, OwnershipLost):
            self.request_stop(ShutdownReason.OWNERSHIP_LOST)
            self._begin_shutdown()
            return
        if task in self._expected and (error is None or isinstance(error, AdmissionClosed)):
            return
        role = self._tasks[task]
        if role == "consumer":
            self.unexpected_consumer_exits += 1
        RecoveryEvent("scheduler_task_failed", failure_category=role).emit(level=logging.WARNING)
        outcome = type(error).__name__ if error else ("cancelled" if task.cancelled() else "returned")
        logger.error("Scheduler %s task %s %s", role, task.get_name(), outcome)
        if self._failure is None:
            self._failure = SchedulerTaskFailed(f"{role} {task.get_name()} {outcome}")
            self._failure.__cause__ = error
        self.request_stop(ShutdownReason.INTERNAL_TASK_FAILURE)
        self._begin_shutdown()

    def request_stop(self, reason: ShutdownReason) -> None:
        """Synchronous, monotone stop signal. Never await shutdown from a child."""
        if self._guard is not None:
            if not self._guard.is_owned:
                reason = ShutdownReason.OWNERSHIP_LOST
            self._guard.close_admission()
        if reason == ShutdownReason.OWNERSHIP_LOST:
            if not self._lost.is_set():
                RecoveryEvent("ownership_lost").emit(level=logging.WARNING)
            if self._guard is not None:
                self._guard.mark_lost()
            self._lost.set()
        if self._reason in (None, ShutdownReason.DEPLOYMENT_SHUTDOWN) or self._lost.is_set():
            self._reason = ShutdownReason.OWNERSHIP_LOST if self._lost.is_set() else reason
        self._stopping = True
        self._running = False
        self._expected.update(task for task in self._tasks if not task.done())
        self._halt.set()
        self._capacity.set()

    def raise_if_failed(self):
        if self._lost.is_set():
            raise OwnershipLost("Scheduler ownership lost")
        if self._failure is not None:
            raise self._failure

    def uses_factory(self, factory: Callable) -> bool:
        return self._store.uses_factory(factory) and self._worker.uses_persistence(self._store)

    def bind_guard(self, guard: SchedulerOwnershipGuard, halt: asyncio.Event,
                   stop: asyncio.Event | None = None) -> None:
        if self._scheduler is not None or self._guard is not None or not guard.is_owned:
            raise OwnershipLost("Cannot bind scheduler ownership")
        self._worker.bind_guard(guard)
        self._halt = halt
        self._external_stop = stop
        self._guard = guard
        self._recovery = RecoveryManager(self._store, self.config, submit=self._submit,
                                         checkpoint=self._checkpoint)

    def _checkpoint(self):
        if self._external_stop is not None and self._external_stop.is_set():
            self.request_stop(ShutdownReason.DEPLOYMENT_SHUTDOWN)
        if self._guard is not None and not self._guard.is_owned:
            raise OwnershipLost("Scheduler ownership lost")
        if self._stopping or (self._guard is not None and not self._running):
            raise AdmissionClosed()

    async def _submit(self, operation, *args, **kwargs):
        self._checkpoint()
        if self._guard is not None:
            return await self._guard.admit(operation, *args, **kwargs)
        if getattr(self._store, "requires_scheduler_guard", False) is True:
            raise OwnershipLost("Missing scheduler ownership")
        return await asyncio.to_thread(operation, *args, **kwargs)

    async def start(self) -> None:
        """Idempotent startup. Initial catch-up runs off the startup path."""
        async with self._lifecycle:
            if self._stopping:
                raise RuntimeError("Create a fresh scheduler after shutdown")
            if self._scheduler is not None:
                return
            if self._guard is None and getattr(self._store, "requires_scheduler_guard", False) is True:
                raise OwnershipLost("Start the scheduler through serve()")
            zone = ZoneInfo(self.config.timezone)
            scheduler = self._factory(timezone=zone, event_loop=asyncio.get_running_loop())
            scheduler.add_listener(self._misfire, EVENT_JOB_MISSED)
            for label in self.config.times():
                scheduler.add_job(
                    self._signal,
                    trigger=CronTrigger(hour=label.hour, minute=label.minute, second=0, timezone=zone),
                    id=f"scraping-{label:%H%M}", replace_existing=True,
                    coalesce=True, max_instances=1,
                    misfire_grace_time=self.config.misfire_grace_seconds,
                )
            self._scheduler = scheduler
            try:
                scheduler.start()
                self._running = True
                self._spawn("producer", "scraping-slots", self._produce())
                self._spawn("feeder", "scraping-dispatch", self._feed())
                for i in range(self.config.worker_count):
                    self._spawn("consumer", f"scraping-{i}", self._consume())
                self._wake.set()
            except BaseException:
                self.request_stop(ShutdownReason.INTERNAL_TASK_FAILURE)
                try:
                    await self.shutdown()
                except Exception:
                    logger.error("Scheduler startup cleanup failed")
                raise

    async def _signal(self) -> None:
        if self._running and (self._guard is None or self._guard.is_owned):
            self._wake.set()

    def _misfire(self, event) -> None:
        logger.warning("Missed %s at %s; checking recent slots", event.job_id, event.scheduled_run_time)
        if self._running and (self._guard is None or self._guard.is_owned):
            self._wake.set()

    async def _produce(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), self.config.recovery_interval)
            except TimeoutError:
                pass
            self._wake.clear()
            if self._stopping:
                return
            self._checkpoint()
            slots = await self._recovery.scan(self._clock().astimezone(UTC))
            self.last_recovery_scan = self._clock().astimezone(UTC)
            RecoveryEvent("recovery_scan").emit(level=logging.DEBUG)
            self._checkpoint()
            await self.reconcile(slots)

    async def reconcile(self, recovered: set[datetime] | None = None) -> None:
        """Create missing slots and signal dispatch without blocking on queue capacity."""
        async with self._scan:
            if self._stopping:
                return
            self._checkpoint()
            now = self._clock()
            due = self.config.due(now)
            self._prepared.intersection_update(due)
            for slot in due:
                if self._stopping:
                    break
                if slot in self._prepared:
                    continue
                try:
                    created = await self._submit(self._store.prepare_slot, slot)
                    self._checkpoint()
                except (OwnershipLost, AdmissionClosed):
                    raise
                except Exception as exc:
                    logger.error("Slot creation failed for %s (%s)", slot, type(exc).__name__)
                    RecoveryEvent("creation_failed").emit()
                    continue
                self.last_slot = slot
                RecoveryEvent("slot_prepared", scheduled_at=slot, created_runs=created).emit()
                self._prepared.add(slot)
                self._slots.add(slot)
            self._checkpoint()
            self._slots.update(recovered or due)
            self._ready.set()

    async def _feed(self) -> None:
        while True:
            await self._ready.wait()
            self._ready.clear()
            while self._slots and not self._stopping:
                slot = min(self._slots)
                self._slots.remove(slot)
                self._checkpoint()
                await self._dispatch(slot)
            if self._stopping:
                return

    async def _dispatch(self, slot: datetime) -> None:
        after = None
        while not self._stopping and self.config.remaining(self._clock(), slot):
            self._checkpoint()
            try:
                ids = await asyncio.to_thread(
                    self._store.pending_ids, slot, after,
                    min(self.config.queue_capacity, self.config.recovery_batch_size),
                )
            except (OwnershipLost, AdmissionClosed):
                raise
            except Exception as exc:
                RecoveryEvent("dispatch_failed").emit()
                logger.error("Pending run discovery failed for %s (%s)", slot, type(exc).__name__)
                return
            self._checkpoint()
            if not ids:
                return
            for run_id in ids:
                if self._stopping or not self.config.remaining(self._clock(), slot):
                    return
                if run_id not in self._active:
                    self._active.add(run_id)
                    try:
                        # Wait outside Queue.put. Once capacity is available,
                        # asyncio.Queue.put performs its put_nowait without yielding.
                        while self._queue.full():
                            self._checkpoint()
                            self._capacity.clear()
                            await self._capacity.wait()
                        self._checkpoint()
                        await self._queue.put((run_id, slot))
                        self._admitted[run_id] = asyncio.get_running_loop().time()
                    except BaseException:
                        self._active.discard(run_id)
                        raise
            after = ids[-1]

    def _cancel_attempt(self, attempt, reason):
        if self._lost.is_set() or (self._guard is not None and not self._guard.is_owned):
            reason = Category.OWNERSHIP_LOST
        if not attempt.done() and not attempt.cancelling():
            attempt.cancel(reason)

    async def _consume(self) -> None:
        consumer = asyncio.current_task()
        while not self._stopping and not consumer.cancelling():
            run_id, slot = await self._queue.get()
            self._capacity.set()
            executing = False
            try:
                self._checkpoint()
                now = self._clock()
                remaining = self.config.remaining(now, slot)
                clock = asyncio.get_running_loop().time()
                wait = clock - self._admitted.pop(run_id, clock)
                RecoveryEvent("dequeued", run_id, queue_wait_seconds=wait, pending_age_seconds=max(
                    0, (now.astimezone(UTC) - slot).total_seconds(),
                )).emit()
                if not remaining:
                    logger.warning("Collection window closed; run %s left pending", run_id)
                    continue
                # Cancel only this attempt at closing time, keeping the consumer
                # available. Consumer cancellation forwards its shutdown reason.
                self._checkpoint()
                executing = True
                attempt = asyncio.create_task(self._worker.run_pending(run_id, slot))
                self._busy[consumer] = attempt
                timer = asyncio.get_running_loop().call_later(
                    remaining, self._cancel_attempt, attempt, Category.COLLECTION_WINDOW_EXPIRED,
                )
                try:
                    outcome = await attempt
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    RecoveryEvent("attempt_cancelled", run_id).emit()
                    continue
                finally:
                    timer.cancel()
                    self._busy.pop(consumer, None)
                if outcome.status == "PENDING":
                    logger.info("Scrape run %s awaiting retry", run_id)
                elif outcome.status != "SUCCESS":
                    logger.warning("Scrape run %s finished with %s", run_id, outcome.status)
            except (OwnershipLost, AdmissionClosed):
                raise
            except CommitOutcomeUnknown:
                RecoveryEvent("outcome_unknown", run_id).emit()
                logger.error("Unconfirmed commit for run %s. Reconciliation required", run_id)
            except RunStateError:
                logger.info("Run %s already claimed or completed", run_id)
            except Exception as exc:
                if not executing:
                    raise
                RecoveryEvent("execution_failed", run_id).emit()
                logger.error("Scrape execution failed for %s (%s)", run_id, type(exc).__name__)
            finally:
                self._active.discard(run_id)
                self._queue.task_done()

    def _begin_shutdown(self):
        if self._shutdown_task is None:
            self.request_stop(ShutdownReason.DEPLOYMENT_SHUTDOWN)
            self._shutdown_task = asyncio.create_task(self._drain(), name="scraping-shutdown")

    async def shutdown(self) -> None:
        """Close admission once, then join the same cleanup on every call."""
        self._begin_shutdown()
        try:
            await asyncio.shield(self._shutdown_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._shutdown_task)
            raise

    async def _drain(self) -> None:
        """Discard unclaimed hints. Only already executing attempts receive grace."""
        try:
            if self._scheduler is not None:
                self._scheduler.shutdown(wait=False)
        finally:
            for task in self._tasks:
                if task not in self._busy and not task.done():
                    task.cancel()
            while not self._queue.empty():
                key, _ = self._queue.get_nowait()
                self._active.discard(key)
                self._admitted.pop(key, None)
                self._queue.task_done()
            if self._busy and not self._lost.is_set():
                lost = asyncio.create_task(self._lost.wait())
                try:
                    async with asyncio.timeout(self.config.shutdown_timeout):
                        while self._busy and not self._lost.is_set():
                            await asyncio.wait((*self._busy, lost), return_when=asyncio.FIRST_COMPLETED)
                except TimeoutError:
                    logger.warning("Active scrape drain deadline reached")
                finally:
                    lost.cancel()
                    await asyncio.gather(lost, return_exceptions=True)
            reason = (Category.WORKER_INTERRUPTED if self._reason == ShutdownReason.INTERNAL_TASK_FAILURE
                      else Category.DEPLOYMENT_SHUTDOWN)
            for attempt in tuple(self._busy.values()):
                self._cancel_attempt(attempt, reason)
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._active.clear()
            self._admitted.clear()
            self._slots.clear()
            self._scheduler = None
