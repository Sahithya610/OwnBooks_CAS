import hashlib
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.session import SessionLocal
from app.db.models import Report


def test_invalid_report_status_is_rejected():
    db = SessionLocal()

    report = Report(
        file_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
        filename="invalid_status_test.pdf",
        investor_ref="TEST_INVESTOR_004",
        status="INVALID_STATUS"
    )

    try:
        db.add(report)

        with pytest.raises(IntegrityError):
            db.commit()

        db.rollback()

        print("\nInvalid report status correctly rejected!")

    finally:
        db.rollback()
        db.close()


def test_valid_report_status_is_accepted():
    db = SessionLocal()

    report = Report(
        file_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
        filename="valid_status_test.pdf",
        investor_ref="TEST_INVESTOR_005",
        status="RECEIVED"
    )

    try:
        db.add(report)
        db.commit()

        print("\nValid report status accepted!")

    finally:
        db.rollback()

        if report.id is not None:
            existing = db.get(Report, report.id)
            if existing:
                db.delete(existing)
                db.commit()

        db.close()