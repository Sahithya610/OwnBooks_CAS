from sqlalchemy import func, select

from app.db.models import ArbitrageFund, ConfigRule, Holding, Job, Report, Result, Transaction
from app.db.session import engine


if __name__ == "__main__":
    with engine.connect() as conn:
        for model in (Report, Job, Holding, Transaction, ArbitrageFund, Result, ConfigRule):
            count = conn.scalar(select(func.count()).select_from(model))
            print(f"{model.__tablename__}: {count} records")
