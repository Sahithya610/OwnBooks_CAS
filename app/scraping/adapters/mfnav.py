"""MFNAV daily scheme feed. See https://mfnav.in/api-docs and /terms.

Register LATEST_URL for a daily snapshot, or date_url(day) for a specific day.
Only the published scheme and NAV data is consumed, never calculated metrics.
"""

import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import NoReturn

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from app.scraping.adapters.base import NAVBatch, NAVResult
from app.scraping.fetcher import FetchResult, HTTPFetcher
from app.scraping.urls import normalize_website_url
from app.scraping.validation import parse_observation_date


_DATE_ROOT = "https://mfnav.in/api/date/"
LATEST_URL = _DATE_ROOT + "latest"
_PAGE_SIZE = 10_000
_MAX_PAGES = 20


def date_url(day: date) -> str:
    """Return the registry URL for one publication date."""
    return _DATE_ROOT + day.isoformat()


def _reject_constant(token: str) -> NoReturn:
    raise ValueError("Non-finite JSON number")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _payload(response: FetchResult) -> dict:
    if response.status_code != 200:
        raise ValueError("Expected a complete MFNAV response")
    data = json.loads(
        response.content, parse_float=Decimal, parse_constant=_reject_constant,
        object_pairs_hook=_unique_fields,
    )
    if not isinstance(data, dict):
        raise ValueError("Expected an MFNAV object")
    return data


class _Scheme(BaseModel):
    model_config = ConfigDict(strict=True)

    scheme_code: PositiveInt
    scheme_name: str
    nav: Decimal | int
    # Metadata is checked separately so a new optional field format cannot
    # change the established price collection contract.
    fund_house: object = None
    isin: object = None
    category: object = None
    sub_category: object = None
    scheme_category: object = None
    scheme_sub_category: object = None


class _Page(BaseModel):
    model_config = ConfigDict(strict=True)

    nav_date: str
    data: list[_Scheme]
    total: int = Field(ge=0)
    page: PositiveInt
    page_size: PositiveInt


def _diagnostic_name(name: str) -> str:
    """Allow ordinary scheme labels only. Screen the entire name before clipping."""
    label = " ".join(name.split())
    if (not re.fullmatch(r"[A-Za-z0-9 &'.,()%/+-]+", label)
            or re.search(r"(?i)\b(?:bearer|basic|auth(?:orization)?|cookie|password|passwd|pwd|"
                         r"secret|token|api[ -]?key|credentials?|private[ -]?key|access[ -]?key|"
                         r"session|access[ -]?token|client[ -]?secret)\b"
                         r"|[A-Za-z0-9]{24,}|//|eyJ[A-Za-z0-9]+\.", label)):
        return "[redacted]"
    return label[:160]


class MFNAVValidationError(ValueError):
    """Bounded public diagnostic. The original ValidationError stays chained."""

    def __init__(self, error: ValidationError, model: type[BaseModel], *,
                 page: int | None = None, record_index: int | None = None,
                 row: _Scheme | None = None):
        errors = error.errors(include_input=False, include_context=False, include_url=False)
        # Report only the first issue, even when a union produces multiple errors.
        # Never serialize msg, the original exception, or arbitrary location keys.
        first = errors[0] if errors else {}
        loc = first.get("loc", ())
        fields = model.model_fields
        field = loc[0] if loc else None
        if len(loc) >= 2 and type(loc[1]) is int and loc[1] >= 0:
            if model is _Page and field == "data":
                record_index = loc[1]
                fields = _Scheme.model_fields
                field = loc[2] if len(loc) > 2 else None
            elif model is NAVBatch and field == "observations":
                page = loc[1] // _PAGE_SIZE + 1
                record_index = loc[1] % _PAGE_SIZE
                fields = NAVResult.model_fields
                field = loc[2] if len(loc) > 2 else None
        code = first.get("type")
        self.diagnostic = {
            "model": model.__name__,
            "page": page,
            "record_index": record_index,
            "field": field if field in fields else "unknown",
            "code": code if code in {
                "missing", "int_type", "string_type", "string_too_short", "decimal_type",
                "is_instance_of", "greater_than", "greater_than_equal", "less_than",
                "model_type", "list_type", "tuple_type", "date_type", "datetime_type",
                "timezone_aware", "finite_number", "extra_forbidden", "value_error",
            } else "unknown",
            "error_count": error.error_count(),
        }
        if model is NAVResult and row is not None:
            # Only a strictly validated _Scheme reaches individual result construction.
            scheme = row.scheme_code
            self.diagnostic.update(
                scheme_code=scheme if type(scheme) is int and 0 < scheme < 10**20 else None,
                scheme_name=_diagnostic_name(row.scheme_name),
                nav_value=str(Decimal(row.nav)),
            )
        # Keep the database failure message bounded even for pathological numeric
        # tokens. The structured event retains the exact Decimal string.
        summary = self.diagnostic.copy()
        if len(summary.get("nav_value", "")) > 1024:
            summary["nav_value"] = "[see structured event]"
        super().__init__("MFNAV validation failed: " + " ".join(
            f"{key}={value}" for key, value in summary.items() if value is not None
        ))


@contextmanager
def validation_context(model: type[BaseModel], *, page: int | None = None,
                       record_index: int | None = None, row: _Scheme | None = None) -> Iterator[None]:
    """Pages start at one. Record indexes start at zero within each page."""
    try:
        yield
    except ValidationError as exc:
        raise MFNAVValidationError(exc, model, page=page, record_index=record_index, row=row) from exc


class MFNAVProvider:
    """Fetch the entire reported date snapshot before handing it to the worker."""

    def __init__(self, *, on_snapshot: Callable[[list[tuple[_Scheme, datetime]]], None] | None = None):
        self._on_snapshot = on_snapshot

    async def _pages(self, website_url: str, fetcher: HTTPFetcher) -> AsyncIterator[tuple[date, _Page, FetchResult]]:
        url = normalize_website_url(website_url)
        if url == LATEST_URL:
            latest = _payload(await fetcher.fetch_json(LATEST_URL))
            day = parse_observation_date(latest.get("latest_nav_date"))
        elif url.startswith(_DATE_ROOT):
            day = parse_observation_date(url.removeprefix(_DATE_ROOT))
        else:
            raise ValueError("Expected an MFNAV date endpoint")

        received = 0
        total = None
        for number in range(1, _MAX_PAGES + 1):
            endpoint = f"{date_url(day)}?page={number}&page_size={_PAGE_SIZE}"
            response = await fetcher.fetch_json(endpoint)
            with validation_context(_Page, page=number):
                page = _Page.model_validate(_payload(response))
            if total is None:
                total = page.total
            if (
                parse_observation_date(page.nav_date) != day
                or page.page != number
                or page.page_size != _PAGE_SIZE
                or page.total != total
                or len(page.data) != min(_PAGE_SIZE, total - received)
            ):
                raise ValueError("Incomplete or inconsistent MFNAV page")
            yield day, page, response
            received += len(page.data)
            if received == total:
                return
        raise ValueError("MFNAV snapshot exceeded the page limit")

    async def metadata_rows(self, fetcher: HTTPFetcher) -> list[tuple[_Scheme, datetime]]:
        """Return only after every page for the latest publication has arrived."""
        rows = []
        async for _, page, response in self._pages(LATEST_URL, fetcher):
            rows.extend((row, response.fetched_at) for row in page.data)
        return rows

    async def collect(self, *, website_url: str, fetcher: HTTPFetcher) -> NAVBatch:
        observations: list[NAVResult] = []
        snapshot = [] if self._on_snapshot and normalize_website_url(website_url) == LATEST_URL else None
        async for day, page, response in self._pages(website_url, fetcher):
            number = page.page
            if snapshot is not None:
                snapshot.extend((row, response.fetched_at) for row in page.data)
            for index, row in enumerate(page.data):
                with validation_context(NAVResult, page=number, record_index=index, row=row):
                    observations.append(NAVResult(
                        fund_name=row.scheme_name,
                        observation_date=day,
                        closing_nav=Decimal(row.nav),
                        scraped_at=response.fetched_at,
                        source_name="MFNAV",
                        source_identifier=str(row.scheme_code),
                        # The date feed has no documented provider update timestamp.
                        source_updated_at=None,
                    ))
        with validation_context(NAVBatch):
            batch = NAVBatch(observations=tuple(observations), response_code=response.status_code)
        if snapshot is not None:
            try:
                self._on_snapshot(snapshot)
            except Exception:
                logging.error("Unable to submit MFNAV metadata snapshot")
        return batch
