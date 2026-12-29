# Scraping schema review before release

Proposed PostgreSQL DDL in execution order. Review only. Use the dedicated
Alembic environment for authorized changes. It manages public.alembic_version_scraping
separately. No CAS revision is a parent. No existing table is silently skipped.

## a16b7c8d9e20 (root)

The historical count is 9 + 10 + 7 + 10 = 36 columns, four PKs, three FKs,
two extra unique constraints, six checks and ten explicit nonunique indexes.
UUIDs are supplied by writers. updated_at has no update trigger. Unspecified
columns are nullable except primary keys. This root is forward-only to prevent
loss of adopted tables.

```sql
CREATE TABLE public.scrape_targets (
    id UUID PRIMARY KEY,
    company_name VARCHAR(255) NOT NULL,
    website_url VARCHAR NOT NULL,
    domain VARCHAR(255) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_checked_at TIMESTAMPTZ,
    last_success_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ix_scrape_targets_domain ON public.scrape_targets (domain);

CREATE INDEX ix_scrape_targets_is_active ON public.scrape_targets (is_active);

CREATE TABLE public.scrape_runs (
    id UUID PRIMARY KEY,
    target_id UUID NOT NULL,
    scheduled_at TIMESTAMPTZ NOT NULL,
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    response_code INTEGER,
    error_message VARCHAR(2000),
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT scrape_runs_target_id_fkey FOREIGN KEY (target_id) REFERENCES public.scrape_targets (id) ON DELETE RESTRICT,
    CONSTRAINT uq_scrape_run_slot UNIQUE (target_id, scheduled_at),
    CONSTRAINT uq_scrape_run_id_status UNIQUE (id, status),
    CONSTRAINT check_scrape_run_status CHECK (status IN ('PENDING', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED', 'RATE_LIMITED')),
    CONSTRAINT check_scrape_run_retry_count CHECK (retry_count >= 0)
);

CREATE INDEX ix_scrape_runs_scheduled_at ON public.scrape_runs (scheduled_at);

CREATE INDEX ix_scrape_runs_status ON public.scrape_runs (status);

CREATE TABLE public.fund_observations (
    id UUID PRIMARY KEY,
    scrape_run_id UUID NOT NULL,
    run_status VARCHAR(20) NOT NULL DEFAULT 'SUCCESS',
    fund_name VARCHAR(255) NOT NULL,
    observation_date DATE NOT NULL,
    closing_units NUMERIC(20,6) NOT NULL,
    scraped_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT check_observation_closing_units CHECK (closing_units >= 0),
    CONSTRAINT check_observation_success CHECK (run_status = 'SUCCESS'),
    CONSTRAINT fk_observation_successful_run FOREIGN KEY (scrape_run_id, run_status) REFERENCES public.scrape_runs (id, status) ON DELETE RESTRICT
);

CREATE INDEX ix_fund_observations_scrape_run_id ON public.fund_observations (scrape_run_id);

CREATE INDEX ix_fund_observations_fund_name ON public.fund_observations (fund_name);

CREATE INDEX ix_fund_observations_observation_date ON public.fund_observations (observation_date);

CREATE TABLE public.nav_observations (
    id UUID PRIMARY KEY,
    scrape_run_id UUID NOT NULL,
    run_status VARCHAR(20) NOT NULL DEFAULT 'SUCCESS',
    fund_name VARCHAR NOT NULL,
    observation_date DATE NOT NULL,
    closing_nav NUMERIC(24,10) NOT NULL,
    scraped_at TIMESTAMPTZ NOT NULL,
    source_name VARCHAR NOT NULL,
    source_identifier VARCHAR NOT NULL,
    source_updated_at TIMESTAMPTZ,
    CONSTRAINT check_nav_positive CHECK (closing_nav > 0),
    CONSTRAINT check_nav_success CHECK (run_status = 'SUCCESS'),
    CONSTRAINT fk_nav_successful_run FOREIGN KEY (scrape_run_id, run_status) REFERENCES public.scrape_runs (id, status) ON DELETE RESTRICT
);

CREATE INDEX ix_nav_observations_scrape_run_id ON public.nav_observations (scrape_run_id);

CREATE INDEX ix_nav_observations_observation_date ON public.nav_observations (observation_date);

CREATE INDEX ix_nav_observations_source_identifier ON public.nav_observations (source_identifier);
```

## b27c8d9e0f31 (parent a16b7c8d9e20)

Quiesce all writers. Every existing run becomes LEGACY. Preserve original
statuses and timestamps and leave ownership null. Every existing target starts
with zero consecutive failures. No observations change. Expect table locks,
a full run backfill and scans to validate checks and build indexes.

```sql
ALTER TABLE public.scrape_runs
    ADD COLUMN next_retry_at TIMESTAMPTZ,
    ADD COLUMN lease_token UUID,
    ADD COLUMN lease_expires_at TIMESTAMPTZ,
    ADD COLUMN failure_category VARCHAR(50),
    ADD COLUMN worker_id VARCHAR(128),
    ADD COLUMN last_heartbeat_at TIMESTAMPTZ,
    ADD COLUMN last_attempt_at TIMESTAMPTZ,
    ADD COLUMN retry_deadline_at TIMESTAMPTZ,
    ADD COLUMN execution_origin VARCHAR(16);

UPDATE public.scrape_runs SET execution_origin = 'LEGACY' WHERE execution_origin IS NULL;

ALTER TABLE public.scrape_runs ALTER COLUMN execution_origin SET NOT NULL;

ALTER TABLE public.scrape_runs ADD CONSTRAINT ck_scrape_run_execution_origin CHECK (execution_origin IN ('SCHEDULED', 'MANUAL', 'LEGACY'));

ALTER TABLE public.scrape_runs ADD CONSTRAINT ck_scrape_run_lease CHECK ((lease_token IS NULL AND lease_expires_at IS NULL AND worker_id IS NULL
 AND last_heartbeat_at IS NULL AND (status <> 'RUNNING' OR execution_origin <> 'SCHEDULED'))
OR (execution_origin = 'SCHEDULED' AND status = 'RUNNING'
 AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL
 AND worker_id IS NOT NULL AND length(trim(worker_id)) > 0
 AND last_heartbeat_at IS NOT NULL AND last_attempt_at IS NOT NULL
 AND started_at IS NOT NULL AND completed_at IS NULL
 AND retry_deadline_at IS NOT NULL AND retry_deadline_at > scheduled_at
 AND last_heartbeat_at >= last_attempt_at AND lease_expires_at > last_heartbeat_at));

ALTER TABLE public.scrape_runs ADD CONSTRAINT ck_scrape_run_retry CHECK ((execution_origin IN ('MANUAL', 'LEGACY') AND next_retry_at IS NULL AND retry_deadline_at IS NULL)
OR (execution_origin = 'SCHEDULED' AND (
 (status = 'PENDING' AND completed_at IS NULL AND (
   (next_retry_at IS NULL AND retry_deadline_at IS NULL AND retry_count = 0
    AND started_at IS NULL AND last_attempt_at IS NULL AND failure_category IS NULL
    AND error_message IS NULL)
   OR (next_retry_at IS NOT NULL AND retry_deadline_at IS NOT NULL
       AND next_retry_at < retry_deadline_at AND retry_deadline_at > scheduled_at
       AND started_at IS NOT NULL AND last_attempt_at IS NOT NULL AND next_retry_at > last_attempt_at
       AND failure_category IS NOT NULL AND length(trim(failure_category)) > 0
       AND error_message IS NOT NULL AND length(trim(error_message)) > 0)))
 OR (status <> 'PENDING' AND next_retry_at IS NULL
     AND (retry_deadline_at IS NULL OR retry_deadline_at > scheduled_at)))));

ALTER TABLE public.scrape_targets
    ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN last_failure_at TIMESTAMPTZ,
    ADD COLUMN last_failure_category VARCHAR(50),
    ADD COLUMN suspended_until TIMESTAMPTZ;

ALTER TABLE public.scrape_targets ADD CONSTRAINT ck_target_failure_count CHECK (consecutive_failures >= 0);

CREATE INDEX ix_scrape_run_due ON public.scrape_runs (next_retry_at, id)
WHERE execution_origin = 'SCHEDULED' AND status = 'PENDING' AND next_retry_at IS NOT NULL;

CREATE INDEX ix_scrape_run_expiry ON public.scrape_runs (lease_expires_at, id)
WHERE execution_origin = 'SCHEDULED' AND status = 'RUNNING' AND lease_expires_at IS NOT NULL;

CREATE INDEX ix_scrape_run_pending_slot ON public.scrape_runs (scheduled_at, id)
WHERE execution_origin = 'SCHEDULED' AND status = 'PENDING';
```

## Recovery downgrade

Online only. Require explicit loss acknowledgement after backup and draining.
Acquire exclusive locks on both parent tables. Refuse if any run is PENDING or
RUNNING, has active lease or retry scheduling state, or a target is suspended.
Do not downgrade the root. Historical provenance, completed attempt metadata
and circuit history are lost if the following downgrade is approved.

```sql
DROP INDEX public.ix_scrape_run_due;

DROP INDEX public.ix_scrape_run_expiry;

DROP INDEX public.ix_scrape_run_pending_slot;

ALTER TABLE public.scrape_runs DROP CONSTRAINT ck_scrape_run_execution_origin;

ALTER TABLE public.scrape_runs DROP CONSTRAINT ck_scrape_run_lease;

ALTER TABLE public.scrape_runs DROP CONSTRAINT ck_scrape_run_retry;

ALTER TABLE public.scrape_runs
    DROP COLUMN next_retry_at,
    DROP COLUMN lease_token,
    DROP COLUMN lease_expires_at,
    DROP COLUMN failure_category,
    DROP COLUMN worker_id,
    DROP COLUMN last_heartbeat_at,
    DROP COLUMN last_attempt_at,
    DROP COLUMN retry_deadline_at,
    DROP COLUMN execution_origin;

ALTER TABLE public.scrape_targets DROP CONSTRAINT ck_target_failure_count;

ALTER TABLE public.scrape_targets
    DROP COLUMN consecutive_failures,
    DROP COLUMN last_failure_at,
    DROP COLUMN last_failure_category,
    DROP COLUMN suspended_until;
```

## c38d9e0f1a42 (parent b27c8d9e0f31)

Permit explicitly reported zero NAVs for segregated portfolios and other
schemes. Keep NUMERIC(24,10), NOT NULL and the successful-run foreign key.
PostgreSQL treats numeric NaN as greater than finite numbers and equal to
itself. The explicit exclusion rejects NaN even for direct database writes.
Existing NaN rows block the upgrade and require review. No rows are repaired
or deleted automatically.
Both directions validate the replacement under the PostgreSQL table lock
before removing the existing constraint. Neither direction edits rows.

### Upgrade

```sql
ALTER TABLE public.nav_observations
    ADD CONSTRAINT check_nav_nonnegative
    CHECK (closing_nav >= 0 AND closing_nav <> 'NaN'::numeric);
ALTER TABLE public.nav_observations DROP CONSTRAINT check_nav_positive;
```

### Downgrade

The first statement fails if any retained price is zero. The migration
transaction then rolls back, preserving the current constraint and revision.

```sql
ALTER TABLE public.nav_observations
    ADD CONSTRAINT check_nav_positive CHECK (closing_nav > 0);
ALTER TABLE public.nav_observations DROP CONSTRAINT check_nav_nonnegative;
```
