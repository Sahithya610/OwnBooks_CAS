import hashlib
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.session import SessionLocal
from app.db.models import Report, Holding, Transaction, ArbitrageFund


def unique_hash():
    return hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest()


def test_invalid_report_status_rejected():
    db = SessionLocal()
    try:
        report = Report(
            file_hash=unique_hash(),
            filename="invalid.pdf",
            investor_ref="TEST001",
            status="INVALID"
        )
        db.add(report)

        with pytest.raises(IntegrityError):
            db.commit()

        print("Invalid report status rejected successfully!")

    finally:
        db.rollback()
        db.close()


def test_negative_holding_units_rejected():
    db = SessionLocal()
    try:
        report = Report(
            file_hash=unique_hash(),
            filename="holding_test.pdf",
            investor_ref="TEST002"
        )
        db.add(report)
        db.flush()

        holding = Holding(
            report_id=report.id,
            amc="Test AMC",
            scheme_name="Test Fund",
            closing_units=-10
        )
        db.add(holding)

        with pytest.raises(IntegrityError):
            db.commit()

        print("Negative holding units rejected successfully!")

    finally:
        db.rollback()
        db.close()


def test_negative_holding_opening_units_rejected():
    db = SessionLocal()
    try:
        report = Report(
            file_hash=unique_hash(),
            filename="negative_opening_units.pdf",
            investor_ref="TEST_OPENING_UNITS",
        )
        db.add(report)
        db.flush()

        holding = Holding(
            report_id=report.id,
            amc="Test AMC",
            scheme_name="Test Fund",
            opening_units=-1,
        )
        db.add(holding)

        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()


def test_negative_transaction_nav_rejected():
    db = SessionLocal()
    try:
        report = Report(
            file_hash=unique_hash(),
            filename="transaction_test.pdf",
            investor_ref="TEST003"
        )
        db.add(report)
        db.flush()

        holding = Holding(
            report_id=report.id,
            amc="Test AMC",
            scheme_name="Test Fund"
        )
        db.add(holding)
        db.flush()

        transaction = Transaction(
            holding_id=holding.id,
            txn_date=__import__("datetime").date.today(),
            txn_type="PURCHASE",
            nav=-5,
            dedupe_key=unique_hash()
        )
        db.add(transaction)

        with pytest.raises(IntegrityError):
            db.commit()

        print("Negative transaction NAV rejected successfully!")

    finally:
        db.rollback()
        db.close()


def test_negative_arbitrage_nav_rejected():
    db = SessionLocal()
    try:
        fund = ArbitrageFund(
            amc="Test AMC",
            scheme_name="Test Arbitrage Fund",
            nav=-10,
            source="TEST"
        )
        db.add(fund)

        with pytest.raises(IntegrityError):
            db.commit()

        print("Negative arbitrage fund NAV rejected successfully!")

    finally:
        db.rollback()
        db.close()
