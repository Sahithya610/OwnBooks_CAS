"""Read the local scheduler's bounded, freshness-checked telemetry."""

from datetime import datetime, timedelta, timezone

from app.scraping.runtime_snapshot import read_snapshot


def healthy() -> bool:
    now = datetime.now(timezone.utc)
    state = read_snapshot(now).scheduler
    return bool(
        state.state == "RUNNING"
        and state.owned
        and (state.backend_pid or 0) > 0
        and state.recovery_healthy
        and state.last_recovery_scan
        and state.recovery_interval
        and timedelta(0) <= now - state.last_recovery_scan <= timedelta(seconds=2 * state.recovery_interval + 20)
        and state.active_consumers
        and state.active_consumers == state.configured_workers
        and not state.unexpected_consumer_exits
    )


if __name__ == "__main__":
    raise SystemExit(0 if healthy() else 1)
