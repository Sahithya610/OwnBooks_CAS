"""Standalone NAV scheduler entry point. Importing this module starts nothing."""

import asyncio
import logging
import os
import signal

from app.scraping.db import dispose_scraping_database, get_scraping_database

from app.scraping.adapters.config import build_registry
from app.scraping.adapters.registry import AdapterRegistry
from app.scraping.fetcher import HTTPFetcher
from app.scraping.persistence import ScrapePersistence
from app.scraping.rate_limiter import GETCoordinator, RequestCoordinator
from app.scraping.scheduler import ScheduleConfig, ScrapeScheduler, ShutdownReason
from app.scraping.scheduler_guard import OwnershipLost, SchedulerOwnershipGuard
from app.scraping.worker import ScrapeWorker
from app.scraping.monitoring import RecoveryEvent, process_events
from app.scraping.runtime_snapshot import RuntimeMonitor


def build_scheduler(
    registry: AdapterRegistry,
    config: ScheduleConfig = ScheduleConfig(),
    *,
    coordinator: GETCoordinator | None = None,
    persistence: ScrapePersistence | None = None,
) -> ScrapeScheduler:
    """Share a single worker, stateless persistence service and HTTP budget."""
    store = persistence if persistence is not None else ScrapePersistence(
        lease_seconds=config.lease_seconds, finalization_seconds=config.finalization_seconds,
        batch_size=config.observation_batch_size,
    )
    budget = coordinator if coordinator is not None else RequestCoordinator()
    worker = ScrapeWorker(HTTPFetcher(coordinator=budget), registry, store,
                          heartbeat_seconds=config.heartbeat_seconds)
    scheduler = ScrapeScheduler(store, worker, config=config)
    if isinstance(budget, RequestCoordinator):
        scheduler.coordinator = budget
    return scheduler


async def _acquire_guard(config: ScheduleConfig) -> SchedulerOwnershipGuard:
    guard = SchedulerOwnershipGuard(config)
    await guard.acquire()
    return guard


async def serve(scheduler: ScrapeScheduler, stop: asyncio.Event) -> None:
    """Observe a single scheduler lifecycle without acquiring another database session."""
    monitor = RuntimeMonitor(scheduler)
    token = process_events.set(monitor.events)
    observer = None
    failed = True
    try:
        if os.getenv("SCRAPING_MONITOR_DIR"):
            observer = asyncio.create_task(monitor.observe(), name="scraping-telemetry")
        await _serve(scheduler, stop)
        failed = False
    finally:
        monitor.finished.set()
        try:
            if observer is not None:
                await asyncio.gather(observer, return_exceptions=True)
                await monitor.write(final=True, failed=failed)
            RecoveryEvent("scheduler_aborted" if failed else "scheduler_stopped").emit()
        finally:
            process_events.reset(token)


async def _serve(scheduler: ScrapeScheduler, stop: asyncio.Event) -> None:
    """Keep the process lock through shutdown and exit on loss of the session."""
    guard = await _acquire_guard(scheduler.config)
    halt = asyncio.Event()
    watchers = []
    closing = False
    monitor = None
    primary = None

    def lost(task):
        # Retrieve even a simultaneous monitor exception. Cleanup is owned by serve.
        if not task.cancelled():
            task.exception()
        if not closing:
            guard.mark_lost()
            scheduler.request_stop(ShutdownReason.OWNERSHIP_LOST)
            halt.set()

    def watch(coro, name):
        try:
            task = asyncio.create_task(coro, name=name)
        except BaseException:
            coro.close()
            raise
        watchers.append(task)
        return task

    try:
        if not scheduler.uses_factory(get_scraping_database().sessions):
            raise RuntimeError("Scheduler and advisory lock require the same scraping database")
        scheduler.bind_guard(guard, halt, stop)
        if stop.is_set():
            return
        monitor = watch(guard.monitor(), "scraping-ownership-monitor")
        monitor.add_done_callback(lost)
        loss = watch(guard.ownership_lost.wait(), "scraping-ownership-loss")
        loss.add_done_callback(lost)
        watch(stop.wait(), "scraping-stop")
        watch(halt.wait(), "scraping-fatal")
        await scheduler.start()
        RecoveryEvent("scheduler_started").emit()
        await asyncio.wait(watchers, return_when=asyncio.FIRST_COMPLETED)
        if monitor.done() or guard.ownership_lost.is_set():
            guard.mark_lost()
            scheduler.request_stop(ShutdownReason.OWNERSHIP_LOST)
        else:
            scheduler.request_stop(ShutdownReason.DEPLOYMENT_SHUTDOWN)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            await scheduler.shutdown()
        except BaseException:
            if primary is None:
                raise
            logging.error("Scheduler cleanup failed during startup or execution failure")
        finally:
            closing = True
            for task in watchers:
                if task is not monitor:
                    task.cancel()
            try:
                await guard.close()
            except BaseException:
                if primary is None:
                    raise
                logging.error("Guard cleanup failed during scheduler failure")
            finally:
                await asyncio.gather(*watchers, return_exceptions=True)

    if monitor is not None and not monitor.cancelled():
        monitor.result()
    if guard.ownership_lost.is_set() or (monitor is not None and monitor.cancelled()):
        raise OwnershipLost("Scheduler ownership monitor stopped unexpectedly")
    scheduler.raise_if_failed()


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        await serve(build_scheduler(build_registry()), stop)
    finally:
        dispose_scraping_database()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
