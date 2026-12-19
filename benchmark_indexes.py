import uuid
import random
from datetime import date, timedelta

from sqlalchemy import text
from app.db.session import engine

random.seed(42)

NUM_HOLDINGS = 1000
TRANSACTIONS_PER_HOLDING = 50
NUM_FUNDS = 10000

today = date.today()

with engine.begin() as conn:

    print("Generating synthetic benchmark data...")

    report_id = uuid.uuid4()

    conn.execute(
        text("""
            INSERT INTO reports
            (id, file_hash, filename, investor_ref, status)
            VALUES
            (:id, :file_hash, :filename, :investor_ref, :status)
        """),
        {
            "id": report_id,
            "file_hash": uuid.uuid4().hex,
            "filename": "benchmark_test.pdf",
            "investor_ref": "BENCHMARK_ONLY",
            "status": "COMPLETED"
        }
    )

    holding_ids = []

    for i in range(NUM_HOLDINGS):
        holding_id = uuid.uuid4()
        holding_ids.append(holding_id)

        conn.execute(
            text("""
                INSERT INTO holdings
                (id, report_id, amc, scheme_name, isin,
                 closing_units, closing_nav, valuation)
                VALUES
                (:id, :report_id, :amc, :scheme_name, :isin,
                 100, 25, 2500)
            """),
            {
                "id": holding_id,
                "report_id": report_id,
                "amc": "Benchmark AMC",
                "scheme_name": f"Benchmark Scheme {i}",
                "isin": f"BENCH{i:010d}"
            }
        )

    print("Holdings inserted.")

    for holding_id in holding_ids:
        transactions = []

        for j in range(TRANSACTIONS_PER_HOLDING):
            txn_date = today - timedelta(days=random.randint(0, 1000))

            transactions.append({
                "id": uuid.uuid4(),
                "holding_id": holding_id,
                "txn_date": txn_date,
                "txn_type": "PURCHASE",
                "amount": 1000,
                "units": 40,
                "nav": 25,
                "dedupe_key": uuid.uuid4().hex
            })

        conn.execute(
            text("""
                INSERT INTO transactions
                (id, holding_id, txn_date, txn_type,
                 amount, units, nav, dedupe_key)
                VALUES
                (:id, :holding_id, :txn_date, :txn_type,
                 :amount, :units, :nav, :dedupe_key)
            """),
            transactions
        )

    print("50,000 transactions inserted.")

    funds = []

    for i in range(NUM_FUNDS):
        funds.append({
            "id": uuid.uuid4(),
            "amc": "Benchmark AMC",
            "scheme_name": f"Benchmark Arbitrage Fund {i}",
            "isin": f"FUND{i % 1000:010d}",
            "nav": 25 + random.random(),
            "nav_date": today - timedelta(days=random.randint(0, 365)),
            "source": "BENCHMARK"
        })

    conn.execute(
        text("""
            INSERT INTO arbitrage_funds
            (id, amc, scheme_name, isin, nav, nav_date, source)
            VALUES
            (:id, :amc, :scheme_name, :isin, :nav, :nav_date, :source)
        """),
        funds
    )

    print("10,000 arbitrage fund records inserted.")

    print("\nRunning benchmark queries...")

    queries = {
        "Transactions": """
            EXPLAIN ANALYZE
            SELECT *
            FROM transactions
            WHERE holding_id = :holding_id
            ORDER BY txn_date
        """,

        "Arbitrage Funds": """
            EXPLAIN ANALYZE
            SELECT *
            FROM arbitrage_funds
            WHERE isin = :isin
            ORDER BY nav_date DESC
        """
    }

    for name, query in queries.items():
        print(f"\n{name} query plan:")

        params = {
            "holding_id": holding_ids[0],
            "isin": "FUND0000000001"
        }

        result = conn.execute(text(query), params)

        for row in result:
            print(row[0])
        print("\nTesting composite indexes with bitmap scans disabled...")

    conn.execute(text("SET LOCAL enable_bitmapscan = OFF"))

    for name, query in queries.items():
        print(f"\n{name}:")

        params = {
            "holding_id": holding_ids[0],
            "isin": "FUND0000000001"
        }

        result = conn.execute(text(query), params)

        for row in result:
            print(row[0])
    print("\nBenchmark completed.")
    print("Synthetic records will be rolled back.")
    raise Exception("ROLLBACK_BENCHMARK_DATA")