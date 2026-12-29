"""Bounded housekeeping and discovery, independent of the queue and HTTP layer."""

import asyncio
from datetime import datetime, timezone

from app.scraping.monitoring import RecoveryEvent
from app.scraping.scheduler_guard import AdmissionClosed, OwnershipLost


class RecoveryManager:
    def __init__(self, store, config, *, submit=asyncio.to_thread, checkpoint=lambda: None):
        self.store = store
        self.config = config
        self.submit = submit
        self.checkpoint = checkpoint
        self.last_scan_ok: bool | None = None

    async def scan(self, now: datetime) -> set[datetime]:
        """Return slots for the existing paginated feeder. Never create historical slots."""
        if now.utcoffset() is None:
            raise ValueError("Recovery requires an aware clock")
        now = now.astimezone(timezone.utc)
        size = self.config.recovery_batch_size
        successful = True
        recent = set(self.config.due(now))
        zone_slots = self.config.today(now)
        eligible = {slot for slot in zone_slots if slot <= now and self.config.remaining(now, slot)}
        for operation, args, kwargs, error in (
            (self.store.recover_expired_leases, (size,), {}, "lease_recovery_failed"),
            (self.store.expire_pending, (), {"limit": size},
             "expiration_failed"),
            (self.store.skip_suspended, (size,), {}, "suspension_scan_failed"),
        ):
            self.checkpoint()
            try:
                await self.submit(operation, *args, **kwargs)
            except (OwnershipLost, AdmissionClosed):
                raise
            except Exception:
                successful = False
                RecoveryEvent(error).emit()
            self.checkpoint()
        if eligible:
            self.checkpoint()
            try:
                retries = await asyncio.to_thread(self.store.due_retries, size)
                self.checkpoint()
                recent.update(slot for _, slot in retries if slot in eligible)
            except (OwnershipLost, AdmissionClosed):
                raise
            except Exception:
                successful = False
                RecoveryEvent("retry_scan_failed").emit()
        self.checkpoint()
        self.last_scan_ok = successful
        return recent
