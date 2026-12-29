"""Website registry operations on a request-scoped SQLAlchemy session."""

from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.scraping.monitoring import RecoveryEvent, after_commit
from app.scraping.schemas import (
    ScrapeTargetCreate, ScrapeTargetListResponse, ScrapeTargetResponse,
    ScrapeTargetUpdate,
)
from app.scraping.urls import extract_domain


MAX_PAGE_SIZE = 100


class DuplicateURL(Exception):
    pass


class TargetNotFound(Exception):
    pass


class WebsiteRegistry:
    """The caller owns the transaction, including the URL lock lifetime."""

    def __init__(self, session: Session):
        # Preserve CSV-only startup without importing database configuration.
        from app.scraping.models import ScrapeTarget

        self.session = session
        self.target = ScrapeTarget

    def _check_url(self, url: str, exclude_id: UUID | None = None) -> None:
        # Serialize writers for this normalized URL. At PostgreSQL READ COMMITTED
        # the separate SELECT sees the previous lock holder's committed change.
        if self.session.get_bind().dialect.name == "postgresql":
            self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": "scrape_targets:" + url},
            )
        query = select(self.target.id).where(self.target.website_url == url)
        if exclude_id is not None:
            query = query.where(self.target.id != exclude_id)
        if self.session.scalar(query.limit(1)) is not None:
            raise DuplicateURL

    def _save(self, target) -> ScrapeTargetResponse:
        self.session.flush()
        return ScrapeTargetResponse.model_validate(target)

    def register(self, data: ScrapeTargetCreate) -> ScrapeTargetResponse:
        self._check_url(data.website_url)
        target = self.target(
            company_name=data.company_name,
            website_url=data.website_url,
            domain=extract_domain(data.website_url),
        )
        self.session.add(target)
        saved = self._save(target)
        notice = RecoveryEvent("target_registered", target_id=saved.id, domain=saved.domain)
        after_commit(self.session, notice)
        return saved

    def list_targets(
        self, page: int = 1, page_size: int = 20, is_active: bool | None = None,
    ) -> ScrapeTargetListResponse:
        if page < 1 or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError("Invalid pagination")
        model = self.target
        query = select(model)
        if is_active is not None:
            query = query.where(model.is_active == is_active)
        total = self.session.scalar(select(func.count()).select_from(query.subquery()))
        offset = (page - 1) * page_size
        items = []
        if offset < total:
            rows = self.session.scalars(
                query.order_by(model.created_at, model.id).offset(offset).limit(page_size)
            )
            items = [ScrapeTargetResponse.model_validate(row) for row in rows]
        return ScrapeTargetListResponse(
            items=items, total=total, page=page, page_size=page_size,
            total_pages=(total + page_size - 1) // page_size,
        )

    def _find(self, target_id: UUID, *, for_update: bool = False):
        target = self.session.get(self.target, target_id, with_for_update=for_update)
        if target is None:
            raise TargetNotFound
        return target

    def get(self, target_id: UUID) -> ScrapeTargetResponse:
        return ScrapeTargetResponse.model_validate(self._find(target_id))

    def update(self, target_id: UUID, data: ScrapeTargetUpdate) -> ScrapeTargetResponse:
        target = self._find(target_id, for_update=True)
        if data.website_url is not None:
            self._check_url(data.website_url, exclude_id=target_id)
            target.website_url = data.website_url
            target.domain = extract_domain(data.website_url)
        if data.company_name is not None:
            target.company_name = data.company_name
        return self._save(target)

    def set_active(self, target_id: UUID, is_active: bool) -> ScrapeTargetResponse:
        target = self._find(target_id, for_update=True)
        target.is_active = is_active
        return self._save(target)
