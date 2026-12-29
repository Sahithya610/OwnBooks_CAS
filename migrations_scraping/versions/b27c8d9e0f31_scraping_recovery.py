"""Scheduled ownership, provenance and target circuit state."""

from alembic import context, op
import sqlalchemy as sa

revision = "b27c8d9e0f31"
down_revision = "a16b7c8d9e20"
branch_labels = None
depends_on = None

UP = (
    """ALTER TABLE public.scrape_runs
    ADD COLUMN next_retry_at TIMESTAMPTZ,
    ADD COLUMN lease_token UUID,
    ADD COLUMN lease_expires_at TIMESTAMPTZ,
    ADD COLUMN failure_category VARCHAR(50),
    ADD COLUMN worker_id VARCHAR(128),
    ADD COLUMN last_heartbeat_at TIMESTAMPTZ,
    ADD COLUMN last_attempt_at TIMESTAMPTZ,
    ADD COLUMN retry_deadline_at TIMESTAMPTZ,
    ADD COLUMN execution_origin VARCHAR(16)""",
    """UPDATE public.scrape_runs SET execution_origin = 'LEGACY' WHERE execution_origin IS NULL""",
    """ALTER TABLE public.scrape_runs ALTER COLUMN execution_origin SET NOT NULL""",
    """ALTER TABLE public.scrape_runs ADD CONSTRAINT ck_scrape_run_execution_origin CHECK (execution_origin IN ('SCHEDULED', 'MANUAL', 'LEGACY'))""",
    """ALTER TABLE public.scrape_runs ADD CONSTRAINT ck_scrape_run_lease CHECK ((lease_token IS NULL AND lease_expires_at IS NULL AND worker_id IS NULL
 AND last_heartbeat_at IS NULL AND (status <> 'RUNNING' OR execution_origin <> 'SCHEDULED'))
OR (execution_origin = 'SCHEDULED' AND status = 'RUNNING'
 AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL
 AND worker_id IS NOT NULL AND length(trim(worker_id)) > 0
 AND last_heartbeat_at IS NOT NULL AND last_attempt_at IS NOT NULL
 AND started_at IS NOT NULL AND completed_at IS NULL
 AND retry_deadline_at IS NOT NULL AND retry_deadline_at > scheduled_at
 AND last_heartbeat_at >= last_attempt_at AND lease_expires_at > last_heartbeat_at))""",
    """ALTER TABLE public.scrape_runs ADD CONSTRAINT ck_scrape_run_retry CHECK ((execution_origin IN ('MANUAL', 'LEGACY') AND next_retry_at IS NULL AND retry_deadline_at IS NULL)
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
     AND (retry_deadline_at IS NULL OR retry_deadline_at > scheduled_at)))))""",
    """ALTER TABLE public.scrape_targets
    ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN last_failure_at TIMESTAMPTZ,
    ADD COLUMN last_failure_category VARCHAR(50),
    ADD COLUMN suspended_until TIMESTAMPTZ""",
    """ALTER TABLE public.scrape_targets ADD CONSTRAINT ck_target_failure_count CHECK (consecutive_failures >= 0)""",
    """CREATE INDEX ix_scrape_run_due ON public.scrape_runs (next_retry_at, id)
WHERE execution_origin = 'SCHEDULED' AND status = 'PENDING' AND next_retry_at IS NOT NULL""",
    """CREATE INDEX ix_scrape_run_expiry ON public.scrape_runs (lease_expires_at, id)
WHERE execution_origin = 'SCHEDULED' AND status = 'RUNNING' AND lease_expires_at IS NOT NULL""",
    """CREATE INDEX ix_scrape_run_pending_slot ON public.scrape_runs (scheduled_at, id)
WHERE execution_origin = 'SCHEDULED' AND status = 'PENDING'""",
)

DOWN = (
    """DROP INDEX public.ix_scrape_run_due""",
    """DROP INDEX public.ix_scrape_run_expiry""",
    """DROP INDEX public.ix_scrape_run_pending_slot""",
    """ALTER TABLE public.scrape_runs DROP CONSTRAINT ck_scrape_run_execution_origin""",
    """ALTER TABLE public.scrape_runs DROP CONSTRAINT ck_scrape_run_lease""",
    """ALTER TABLE public.scrape_runs DROP CONSTRAINT ck_scrape_run_retry""",
    """ALTER TABLE public.scrape_runs
    DROP COLUMN next_retry_at,
    DROP COLUMN lease_token,
    DROP COLUMN lease_expires_at,
    DROP COLUMN failure_category,
    DROP COLUMN worker_id,
    DROP COLUMN last_heartbeat_at,
    DROP COLUMN last_attempt_at,
    DROP COLUMN retry_deadline_at,
    DROP COLUMN execution_origin""",
    """ALTER TABLE public.scrape_targets DROP CONSTRAINT ck_target_failure_count""",
    """ALTER TABLE public.scrape_targets
    DROP COLUMN consecutive_failures,
    DROP COLUMN last_failure_at,
    DROP COLUMN last_failure_category,
    DROP COLUMN suspended_until""",
)


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    if context.is_offline_mode() or context.get_x_argument(as_dictionary=True).get("discard") != "reviewed":
        raise RuntimeError("Recovery rollback requires online state checks and explicit data-loss approval")
    op.execute("LOCK TABLE public.scrape_runs, public.scrape_targets IN ACCESS EXCLUSIVE MODE")
    unsafe = op.get_bind().scalar(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM public.scrape_runs WHERE status IN ('PENDING', 'RUNNING')
              OR lease_token IS NOT NULL OR next_retry_at IS NOT NULL
        ) OR EXISTS (
            SELECT 1 FROM public.scrape_targets WHERE suspended_until IS NOT NULL
        )
    """))
    if unsafe:
        raise RuntimeError("Resolve outstanding work and suspension state before rollback")
    for statement in DOWN:
        op.execute(statement)
