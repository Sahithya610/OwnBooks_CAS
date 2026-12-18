import hashlib
import uuid

from app.db.session import SessionLocal
from app.db.models import Report


def test_insert_retrieve_delete_report():
    db = SessionLocal()

    report = Report(
        file_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
        filename="test_cas_report.pdf",
        investor_ref="TEST_INVESTOR_001",
        status="RECEIVED"
    )

    try:
        # CREATE: Insert the report
        db.add(report)
        db.commit()

        report_id = report.id
        assert report_id is not None

        print("\nReport inserted successfully!")
        print("Report ID:", report_id)

        # READ: Retrieve the report
        retrieved_report = db.get(Report, report_id)

        assert retrieved_report is not None
        assert retrieved_report.filename == "test_cas_report.pdf"
        assert retrieved_report.investor_ref == "TEST_INVESTOR_001"

        print("Report retrieved successfully!")
        print("Filename:", retrieved_report.filename)

        # DELETE: Remove the test report
        db.delete(retrieved_report)
        db.commit()

        assert db.get(Report, report_id) is None

        print("Test report deleted successfully!")

    except Exception:
        db.rollback()
        raise

    finally:
        # Clean up if an earlier assertion or operation failed
        if report.id is not None:
            remaining_report = db.get(Report, report.id)
            if remaining_report is not None:
                db.delete(remaining_report)
                db.commit()

        db.close()