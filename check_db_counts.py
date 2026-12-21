from sqlalchemy import text
from app.db.session import engine

tables = [
    "reports",
    "jobs",
    "holdings",
    "transactions",
    "arbitrage_funds",
    "results",
    "config_rules"
]

with engine.connect() as conn:
    for table in tables:
        count = conn.execute(
            text(f"SELECT COUNT(*) FROM {table}")
        ).scalar()

        print(f"{table}: {count} records")