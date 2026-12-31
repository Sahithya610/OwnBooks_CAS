"""HTTP interface for the website registry."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.exc import SQLAlchemyError

from app.api.scraping_access import registry_access
from app.scraping.registry import MAX_PAGE_SIZE, DuplicateURL, TargetNotFound, WebsiteRegistry
from app.scraping.schemas import (
    ScrapeTargetCreate, ScrapeTargetListResponse, ScrapeTargetResponse,
    ScrapeTargetStatusUpdate, ScrapeTargetUpdate,
)


router = APIRouter(prefix="/scraping/targets", tags=["Website Registry"],
                   dependencies=[Depends(registry_access, scope="function")])


def registry_session(request: Request):
    from app.scraping.db import get_scraping_db
    from app.scraping.settings import ScrapingConfigurationError, scraping_enabled

    if not scraping_enabled():
        raise HTTPException(503, "Website scraping is disabled")
    try:
        yield from get_scraping_db(writer=request.method in {"POST", "PUT", "PATCH"})
    except ScrapingConfigurationError:
        raise HTTPException(503, "Scraping database unavailable") from None


def get_registry(session=Depends(registry_session)):
    try:
        with session.begin():
            yield WebsiteRegistry(session)
    except DuplicateURL:
        raise HTTPException(409, "Website URL already registered") from None
    except TargetNotFound:
        raise HTTPException(404, "Website target not found") from None
    except SQLAlchemyError:
        raise HTTPException(500, "Website registry operation failed") from None


# Finish the transaction before FastAPI sends a success response.
Registry = Annotated[WebsiteRegistry, Depends(get_registry, scope="function")]


@router.post("", response_model=ScrapeTargetResponse, status_code=status.HTTP_201_CREATED)
def register_target(data: ScrapeTargetCreate, registry: Registry):
    return registry.register(data)


@router.get("", response_model=ScrapeTargetListResponse)
def list_targets(
    registry: Registry,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    is_active: bool | None = None,
):
    return registry.list_targets(page, page_size, is_active)


@router.get("/{id}", response_model=ScrapeTargetResponse)
def get_target(id: UUID, registry: Registry):
    return registry.get(id)


@router.put("/{id}", response_model=ScrapeTargetResponse)
def update_target(id: UUID, data: ScrapeTargetUpdate, registry: Registry):
    return registry.update(id, data)


@router.patch("/{id}/status", response_model=ScrapeTargetResponse)
def update_target_status(id: UUID, data: ScrapeTargetStatusUpdate, registry: Registry):
    return registry.set_active(id, data.is_active)
