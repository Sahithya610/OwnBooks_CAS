from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Result


class ResultRepository:
    """Store JSON-compatible processing results by job."""

    def __init__(self, session: Session):
        self.session = session

    def create(self, job_id: UUID, *, result_json: dict, schema_version: str = "1.0") -> Result:
        result = Result(
            job_id=job_id,
            result_json=result_json,
            schema_version=schema_version,
        )
        self.session.add(result)
        self.session.flush()
        return result

    def get_by_job(self, job_id: UUID) -> Result | None:
        statement = select(Result).where(Result.job_id == job_id)
        return self.session.scalars(statement).one_or_none()
