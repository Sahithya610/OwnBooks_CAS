from sqlalchemy.orm import configure_mappers

from app.db.session import Base
from app.scraping import models as scraping_models  # noqa: F401
from app.db.models import (
    Report,
    Job,
    Holding,
    Transaction,
    ArbitrageFund,
    Result,
    ConfigRule
)


def test_all_models_are_registered():

    expected_tables = {
        "reports",
        "jobs",
        "holdings",
        "transactions",
        "arbitrage_funds",
        "results",
        "config_rules",
    }
    expected_scraping = {
        "scrape_targets",
        "scrape_runs",
        "fund_observations",
        "nav_observations",
        "fund_schemes",
        "metadata_syncs",
    }

    actual_tables = set(Base.metadata.tables.keys())

    assert actual_tables == expected_tables
    assert set(scraping_models.ScrapingBase.metadata.tables) == expected_scraping
    assert actual_tables.isdisjoint(expected_scraping)


def test_model_relationships():

    configure_mappers()

    assert hasattr(Report, "jobs")
    assert hasattr(Report, "holdings")

    assert hasattr(Job, "report")
    assert hasattr(Job, "result")

    assert hasattr(Holding, "report")
    assert hasattr(Holding, "transactions")

    assert hasattr(Transaction, "holding")
    assert hasattr(Result, "job")


def test_primary_keys_exist():

    models = [
        Report,
        Job,
        Holding,
        Transaction,
        ArbitrageFund,
        Result,
        ConfigRule
    ]

    for model in models:
        primary_keys = list(model.__table__.primary_key.columns)

        assert len(primary_keys) >= 1


def test_transaction_dedupe_is_unique():
    unique_constraints = {
        tuple(constraint.columns.keys())
        for constraint in Transaction.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }

    assert ("holding_id", "dedupe_key") in unique_constraints


def test_holding_opening_units_is_nullable_numeric():
    column = Holding.__table__.columns["opening_units"]

    assert column.nullable is True
    assert column.type.precision == 20
    assert column.type.scale == 6


def test_scheme_code_indexes_are_scoped_by_amc():
    holding_indexes = {
        index.name: tuple(column.name for column in index.columns)
        for index in Holding.__table__.indexes
    }
    fund_indexes = {
        index.name: tuple(column.name for column in index.columns)
        for index in ArbitrageFund.__table__.indexes
    }

    assert holding_indexes["ix_holdings_amc_scheme_code"] == ("amc", "scheme_code")
    assert fund_indexes["ix_arbitrage_funds_amc_scheme_code"] == ("amc", "scheme_code")


def test_report_file_hash_is_indexed_but_not_unique():
    column = Report.__table__.columns["file_hash"]
    indexes = {index.name: index for index in Report.__table__.indexes}

    assert column.unique is not True
    assert indexes["ix_reports_file_hash"].unique is False


def test_result_job_id_is_unique():

    column = Result.__table__.columns["job_id"]

    assert column.unique is True
