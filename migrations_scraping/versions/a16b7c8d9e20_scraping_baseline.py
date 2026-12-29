"""Frozen pre-recovery PostgreSQL scraping schema."""

from alembic import op

revision = "a16b7c8d9e20"
down_revision = None
branch_labels = None
depends_on = None

DDL = (
    """CREATE TABLE public.scrape_targets (
    id UUID PRIMARY KEY,
    company_name VARCHAR(255) NOT NULL,
    website_url VARCHAR NOT NULL,
    domain VARCHAR(255) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_checked_at TIMESTAMPTZ,
    last_success_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)""",
    """CREATE INDEX ix_scrape_targets_domain ON public.scrape_targets (domain)""",
    """CREATE INDEX ix_scrape_targets_is_active ON public.scrape_targets (is_active)""",
    """CREATE TABLE public.scrape_runs (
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
)""",
    """CREATE INDEX ix_scrape_runs_scheduled_at ON public.scrape_runs (scheduled_at)""",
    """CREATE INDEX ix_scrape_runs_status ON public.scrape_runs (status)""",
    """CREATE TABLE public.fund_observations (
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
)""",
    """CREATE INDEX ix_fund_observations_scrape_run_id ON public.fund_observations (scrape_run_id)""",
    """CREATE INDEX ix_fund_observations_fund_name ON public.fund_observations (fund_name)""",
    """CREATE INDEX ix_fund_observations_observation_date ON public.fund_observations (observation_date)""",
    """CREATE TABLE public.nav_observations (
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
)""",
    """CREATE INDEX ix_nav_observations_scrape_run_id ON public.nav_observations (scrape_run_id)""",
    """CREATE INDEX ix_nav_observations_observation_date ON public.nav_observations (observation_date)""",
    """CREATE INDEX ix_nav_observations_source_identifier ON public.nav_observations (source_identifier)""",
)


def upgrade() -> None:
    for statement in DDL:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("Refusing to drop historical scraping tables")
