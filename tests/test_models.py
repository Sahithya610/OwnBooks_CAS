from sqlalchemy.orm import configure_mappers

from app.db.session import Base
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
        "config_rules"
    }

    actual_tables = set(Base.metadata.tables.keys())

    assert actual_tables == expected_tables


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

    column = Transaction.__table__.columns["dedupe_key"]

    assert column.unique is True


def test_result_job_id_is_unique():

    column = Result.__table__.columns["job_id"]

    assert column.unique is True