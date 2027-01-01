"""Run via stdin in the isolated CI Compose project after stopping the scheduler."""
import asyncio
import json
import sys
from datetime import datetime, timezone
from unittest.mock import patch

from app.scraping.adapters.mfnav import LATEST_URL
from app.scraping.collect_nav import (
    build_registry, collect, get_scraping_database, print_summary, select_target,
)
from app.scraping.db import get_scraping_db
from app.scraping.fetcher import FetchResult, HTTPFetcher
from app.scraping.registry import WebsiteRegistry
from app.scraping.schemas import ScrapeTargetCreate


async def fake_fetch(self, url, *args, **kwargs):
    day = "2026-12-18"
    payload = {"latest_nav_date": day}
    if "page=" in url:
        payload = {
            "nav_date": day, "page": 1, "page_size": 10000, "total": 1,
            "data": [{"scheme_code": 100033, "scheme_name": "Synthetic", "nav": 980}],
        }
    body = json.dumps(payload)
    return FetchResult(url, url, 200, "application/json", body, datetime.now(timezone.utc), len(body), 0)


if sys.argv[1] == "register":
    for session in get_scraping_db(writer=True):
        with session.begin():
            WebsiteRegistry(session).register(
                ScrapeTargetCreate(company_name="Test mock", website_url=LATEST_URL)
            )
elif sys.argv[1] == "collect":
    db = get_scraping_database()
    target = select_target(db, False)
    with patch.object(HTTPFetcher, "fetch_json", fake_fetch):
        result = asyncio.run(collect(db, target, build_registry()))
    print_summary(db, target.id, result)
    assert result.observation_count == 1
else:
    raise SystemExit("Expected register or collect")
