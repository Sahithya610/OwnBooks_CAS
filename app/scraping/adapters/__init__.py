"""Public contracts and registry for website extraction adapters."""

from app.scraping.adapters.base import (
    ExtractionResult, NAVBatch, NAVProvider, NAVResult, WebsiteAdapter, WebsiteTarget,
)
from app.scraping.adapters.registry import (
    AdapterConflictError,
    AdapterNotFoundError,
    AdapterRegistry,
)

__all__ = [
    "AdapterConflictError",
    "AdapterNotFoundError",
    "AdapterRegistry",
    "ExtractionResult",
    "NAVBatch",
    "NAVProvider",
    "NAVResult",
    "WebsiteAdapter",
    "WebsiteTarget",
]
