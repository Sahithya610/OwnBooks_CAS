"""Shared wall-clock schedule used for dispatch and database admission."""

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


@dataclass(frozen=True)
class ScheduleConfig:
    timezone: str = "Asia/Kolkata"
    start: time = time(17)
    end: time = time(21)
    interval_minutes: int = 30
    worker_count: int = 8
    queue_capacity: int = 128
    max_catch_up_minutes: int = 45
    misfire_grace_seconds: int = 120
    shutdown_timeout: float = 60
    recovery_interval: float = 30
    recovery_batch_size: int = 100
    lease_seconds: int = 120
    heartbeat_seconds: float = 30
    finalization_seconds: int = 300
    observation_batch_size: int = 500
    ownership_check_interval: float = 2.0
    ownership_check_timeout: float = 5.0
    admission_timeout: float = 4.0

    def __post_init__(self) -> None:
        ZoneInfo(self.timezone)
        for boundary in (self.start, self.end):
            if boundary.tzinfo is not None or boundary.second or boundary.microsecond:
                raise ValueError("Use local clock times at whole minutes")
        if self.start >= self.end:
            raise ValueError("Collection window must end later on the same day")
        for value in (
            self.interval_minutes, self.worker_count, self.queue_capacity,
            self.misfire_grace_seconds, self.max_catch_up_minutes,
            self.recovery_batch_size, self.lease_seconds,
            self.finalization_seconds, self.observation_batch_size,
        ):
            if type(value) is not int or value <= 0:
                raise ValueError("Schedule intervals, capacities and grace periods must be positive integers")
        if (self.recovery_batch_size > 1000 or not math.isfinite(self.recovery_interval)
                or self.recovery_interval <= 0 or not 0 < self.heartbeat_seconds < self.lease_seconds):
            raise ValueError("Invalid recovery batch, interval or heartbeat")
        if not math.isfinite(self.shutdown_timeout) or self.shutdown_timeout <= 0:
            raise ValueError("Shutdown timeout must be finite and positive")
        for value in (self.ownership_check_interval, self.ownership_check_timeout, self.admission_timeout):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("Ownership monitoring intervals must be finite and positive")

    def times(self) -> tuple[time, ...]:
        """Enumerate wall-clock starts with an exclusive end."""
        start = self.start.hour * 60 + self.start.minute
        end = self.end.hour * 60 + self.end.minute
        return tuple(time(*divmod(m, 60)) for m in range(start, end, self.interval_minutes))

    def slots(self, day: date) -> tuple[datetime, ...]:
        """Skip missing local times and use the first occurrence of a repeated time."""
        zone = ZoneInfo(self.timezone)
        slots = []
        for label in self.times():
            local = datetime.combine(day, label, tzinfo=zone)
            if local.astimezone(UTC).astimezone(zone).time() == label:
                slots.append(local)
        return tuple(slots)

    def today(self, now: datetime) -> tuple[datetime, ...]:
        day = now.astimezone(ZoneInfo(self.timezone)).date()
        return tuple(slot.astimezone(UTC) for slot in self.slots(day))

    def due(self, now: datetime) -> tuple[datetime, ...]:
        """Recent slots today, represented as UTC instants for the database."""
        if now.utcoffset() is None:
            raise ValueError("Expected an aware clock")
        local = now.astimezone(ZoneInfo(self.timezone))
        if not self.start <= local.time() < self.end:
            return ()
        instant = now.astimezone(UTC)
        cutoff = self.initial_cutoff(now)
        return tuple(
            slot.astimezone(UTC) for slot in self.slots(local.date())
            if cutoff <= slot.astimezone(UTC) <= instant
        )

    def remaining(self, now: datetime, slot: datetime) -> float:
        """Seconds left to collect this day's observations, including across DST."""
        zone = ZoneInfo(self.timezone)
        local = now.astimezone(zone)
        if local.date() != slot.astimezone(zone).date() or not self.start <= local.time() < self.end:
            return 0
        end = datetime.combine(local.date(), self.end, tzinfo=zone)
        return max(0, (end.astimezone(UTC) - now.astimezone(UTC)).total_seconds())

    def closes_at(self, slot: datetime) -> datetime:
        """Exclusive end of the slot's local collection day."""
        zone = ZoneInfo(self.timezone)
        return datetime.combine(slot.astimezone(zone).date(), self.end, tzinfo=zone).astimezone(UTC)

    def initial_cutoff(self, now: datetime) -> datetime:
        """Inclusive oldest initial slot. Retries have their own absolute deadline."""
        local = now.astimezone(ZoneInfo(self.timezone))
        if not self.start <= local.time() < self.end:
            return now.astimezone(UTC)
        opening = datetime.combine(local.date(), self.start, tzinfo=local.tzinfo)
        return max(opening.astimezone(UTC), now.astimezone(UTC) - timedelta(minutes=self.max_catch_up_minutes))


DEFAULT_SCHEDULE = ScheduleConfig()
