# Daily NAV collection

Run one supervised process separately from FastAPI. API replicas and the CAS
scheduler have no startup hooks for this service. Importing the module schedules
nothing. Use Python 3.11+ with IANA timezone data.

## Deployment

Supply SCRAPING_DATABASE_URL and the approved profile described in
[scraping deployment](scraping-deployment.md). Leave CAS DATABASE_URL unchanged.
Use a dedicated PostgreSQL database containing the existing scraping and NAV
tables and the registered targets. The scheduler reads only that database.
Targets registered in a different database will be invisible. The launcher
checks physical connection identity and shares the scraping factory with the worker. It does
no schema setup. Use a direct PostgreSQL session or session pooling because
the process holds a session advisory lock until shutdown. Allow one extra
connection for this lock. A failed heartbeat triggers shutdown.

The following deployment command can write data and make live requests.
Set `SCRAPING_SCHEDULER_ENABLED=true` explicitly in the launcher environment.
Missing or invalid values stop the launcher before database access.
`SCRAPING_ENABLED` controls API access separately. See the
[Docker deployment guide](docker.md) for the additional Compose profile.

    python -m app.scraping.run_scheduler

The default registry maps the MFNAV latest endpoint to its bulk provider.
Register one target for the endpoint. Add other providers in the registry
before activating their targets. Each target gets one job per slot regardless
of the number of funds returned.

## Clock and configuration

APScheduler registers eight daily Asia/Kolkata jobs at 17:00, 17:30, 18:00,
18:30, 19:00, 19:30, 20:00 and 20:30. The end at 21:00 is exclusive.
The scheduler uses the configured local date and stores slot instants in UTC.
Missing local times are skipped and repeated labels select the first occurrence.
Use a same-day window with whole-minute boundaries.

For a custom launcher, pass an asyncio.Event set by your shutdown handler.

```python
from datetime import time
from app.scraping.adapters.config import build_registry
from app.scraping.run_scheduler import build_scheduler, serve
from app.scraping.scheduler import ScheduleConfig

async def run(stop_event):
    config = ScheduleConfig(
        timezone="Asia/Kolkata", start=time(17), end=time(21),
        interval_minutes=30, worker_count=8, queue_capacity=128,
        max_catch_up_minutes=45, misfire_grace_seconds=120,
        shutdown_timeout=60, finalization_seconds=300, observation_batch_size=500,
    )
    await serve(build_scheduler(build_registry(), config), stop_event)
```

## Dispatch and recovery

Startup, periodic recovery scans, cron ticks and misfire notifications trigger reconciliation. Cron
callbacks coalesce. Even after the grace period, recovery considers only
today's slots up to 45 minutes old while the window is open. Each slot uses
its original scheduled_at. Actual start and completion times reflect execution.
Recovered requests obtain the provider's available data at execution time.

The producer selects currently active targets created by the slot time.
Historical activation state is unavailable. It commits PENDING rows using
ON CONFLICT DO NOTHING on (target_id, scheduled_at). Reconciliation preserves
existing rows. A separate feeder pages through pending IDs, remembers admitted
IDs until execution ends and waits for queue capacity. Slot creation can continue during
backpressure. Creation and dispatch errors are logged separately and eligible
slots can be revisited on the next reconciliation.

Eight consumers share a ScrapeWorker and one Phase 4 RequestCoordinator.
Worker count controls jobs. The coordinator controls HTTP concurrency, quotas
and retries. A locked claim changes PENDING to RUNNING or skips a deactivated
target. Worker persistence handles observations and terminal states. Monitor
queue delays and failure logs before increasing throughput. The window limits
how many targets can finish even when all jobs have been created.

SIGINT or SIGTERM stops admission and allows admitted jobs to drain for up
to 60 seconds. The window deadline also cancels active work. Cancellation
attempts to record failure for interrupted claims. Database operations already
in progress may finish later. Unclaimed jobs remain PENDING until recovery or
expiry. Leased attempts are recovered automatically after expiration. Inspect
legacy unleased RUNNING rows manually. Terminal rows are never replayed.
See [Phase 6 recovery](scraping-recovery.md) for the required schema and settings.

The queue and HTTP budget are process-local. The lock discourages accidental
duplicate startup. Per-attempt tokens fence stale database writes. Distributed
operation would also require coordinated dispatch and shared
rate limits across processes.
