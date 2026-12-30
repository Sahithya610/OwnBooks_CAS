"""Explicit provider bindings for the standalone collection process."""

from app.scraping.adapters.mfnav import LATEST_URL, MFNAVProvider
from app.scraping.adapters.registry import AdapterRegistry


def build_registry(*, on_snapshot=None) -> AdapterRegistry:
    """Bind one registered bulk feed. Add other permitted targets here."""
    registry = AdapterRegistry()
    registry.register(LATEST_URL, MFNAVProvider(on_snapshot=on_snapshot))
    return registry
