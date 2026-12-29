"""Website registry input and response schemas."""

from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, NonNegativeInt, PositiveInt,
    StrictBool, StringConstraints, model_validator,
)

from app.scraping.urls import normalize_website_url


CompanyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
WebsiteUrl = Annotated[str, AfterValidator(normalize_website_url)]


class ScrapeTargetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_name: CompanyName
    website_url: WebsiteUrl


class ScrapeTargetUpdate(BaseModel):
    """When the URL changes, the service must also derive the new domain."""

    model_config = ConfigDict(extra="forbid")

    company_name: CompanyName | None = None
    website_url: WebsiteUrl | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Supply at least one field to update")
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Updated fields cannot be null")
        return self


class ScrapeTargetResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    company_name: str
    website_url: str
    domain: str
    is_active: bool
    last_checked_at: datetime | None
    last_success_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ScrapeTargetStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_active: StrictBool


class ScrapeTargetListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ScrapeTargetResponse]
    total: NonNegativeInt
    page: PositiveInt
    page_size: PositiveInt
    total_pages: NonNegativeInt
