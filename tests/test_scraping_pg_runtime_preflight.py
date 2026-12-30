"""Read-only inventory and eligibility. No application engine or advisory lock."""

from tests.scraping_pg_runtime_support import Level, runtime


@runtime(Level.READ_ONLY)
async def test_runtime_preflight(report):
    """The runtime wrapper performs and reports the complete read-only audit."""
    assert report["revision"] == "e5af102b3c64"
