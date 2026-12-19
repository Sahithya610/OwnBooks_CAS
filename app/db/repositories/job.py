from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.db.models import Job


class JobRepository:
    """Create jobs and update their processing lifecycle."""

    def __init__(self, session: Session):
        self.session = session

    def create(self, report_id: UUID, **values) -> Job:
        job = Job(report_id=report_id, **values)
        self.session.add(job)
        self.session.flush()
        return job

    def get_by_id(self, job_id: UUID) -> Job | None:
        statement = (
            select(Job)
            .options(joinedload(Job.result))
            .where(Job.id == job_id)
        )
        return self.session.scalars(statement).unique().one_or_none()

    def update_status(
        self,
        job: Job,
        *,
        status: str,
        attempts: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> Job:
        job.status = status
        if attempts is not None:
            job.attempts = attempts
        job.error_code = error_code
        job.error_message = error_message
        if started_at is not None:
            job.started_at = started_at
        if finished_at is not None:
            job.finished_at = finished_at
        self.session.flush()
        return job
