"""Explicit adapter selection by normalized registry URL."""

from app.scraping.adapters.base import NAVProvider, WebsiteAdapter, WebsiteTarget
from app.scraping.urls import normalize_website_url


class AdapterConflictError(ValueError):
    """A normalized URL already has an adapter registration."""


class AdapterNotFoundError(LookupError):
    """No adapter is registered for the specified target."""


class AdapterRegistry:
    """Map exact URLs to adapters so different fund pages can use different layouts."""

    def __init__(self) -> None:
        self._adapters: dict[str, WebsiteAdapter | NAVProvider] = {}

    def register(self, website_url: str, adapter: WebsiteAdapter | NAVProvider) -> None:
        """Bind one URL without replacing an existing registration."""
        url = normalize_website_url(website_url)
        if url in self._adapters:
            raise AdapterConflictError("An adapter is already registered for this URL")
        self._adapters[url] = adapter

    def for_target(self, target: WebsiteTarget) -> WebsiteAdapter | NAVProvider:
        """Resolve a target using the same normalization as website registration."""
        url = normalize_website_url(target.website_url)
        try:
            return self._adapters[url]
        except KeyError:
            raise AdapterNotFoundError("No adapter registered for this target URL") from None
