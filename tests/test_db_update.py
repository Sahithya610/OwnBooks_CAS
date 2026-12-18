import hashlib
import uuid

from app.db.session import SessionLocal
from app.db.models import Report


def test_update_report():
    db = SessionLocal()

    report = Report(
        file_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
        filename="update_test.pdf",
        investor_ref="TEST_INVESTOR_002",
        status="RECEIVED"
    )

    try:
        # CREATE
        db.add(report)
        db.commit()
        db.refresh(report)

        report_id = report.id
        print("\nTest report created:", report_id)

        # UPDATE
        report.status = "COMPLETED"
        db.commit()
        db.refresh(report)

        print("Report status updated:", report.status)

        assert report.status == "COMPLETED"

        # READ
        updated_report = db.get(Report, report_id)

        assert updated_report is not None
        assert updated_report.status == "COMPLETED"

        print("Updated report retrieved successfully!")

    except Exception:
        db.rollback()
        raise

    finally:
        # DELETE test data
        if report.id is not None:
            remaining_report = db.get(Report, report.id)

            if remaining_report is not None:
                db.delete(remaining_report)
                db.commit()

        db.close()