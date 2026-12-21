import hashlib
import uuid

from app.db.session import SessionLocal
from app.db.models import Report, Job, Holding, Transaction, Result


def test_database_relationships():
    db = SessionLocal()

    report = Report(
        file_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
        filename="relationship_test.pdf",
        investor_ref="TEST_INVESTOR_003",
        status="RECEIVED"
    )

    try:
        # Create a report
        db.add(report)
        db.flush()

        # Create two jobs for the report
        job = Job(report=report, status="QUEUED")

        # Create a holding for the report
        holding = Holding(
            report=report,
            amc="Test AMC",
            scheme_name="Test Arbitrage Fund",
            closing_units=100,
            closing_nav=25,
            valuation=2500
        )

        db.add_all([job, holding])
        db.flush()

        # Create a transaction for the holding
        transaction = Transaction(
            holding=holding,
            txn_date=__import__("datetime").date.today(),
            txn_type="PURCHASE",
            amount=2500,
            units=100,
            nav=25,
            dedupe_key=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest()
        )

        # Create a result for the job
        result = Result(
            job=job,
            schema_version="1.0",
            result_json={"status": "success"}
        )

        db.add_all([transaction, result])
        db.commit()

        # Verify relationships
        db.refresh(report)
        db.refresh(job)
        db.refresh(holding)

        assert len(report.jobs) == 1
        assert len(report.holdings) == 1
        assert len(holding.transactions) == 1
        assert job.result is not None
        assert job.result.result_json["status"] == "success"

        print("\nReport-to-Job relationship verified!")
        print("Report-to-Holding relationship verified!")
        print("Holding-to-Transaction relationship verified!")
        print("Job-to-Result relationship verified!")

    except Exception:
        db.rollback()
        raise

    finally:
        # Delete the test report and its dependent records
        if report.id is not None:
            remaining_report = db.get(Report, report.id)
            if remaining_report is not None:
                db.delete(remaining_report)
                db.commit()

        db.close()