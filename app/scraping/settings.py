"""Explicit environment configuration. Importing this module loads no secrets."""

import os
import re
from dataclasses import dataclass, field

from sqlalchemy.engine import URL, make_url
from app.compose_database import database_url

TEST_RUNTIME_ROLE = "ownbooks_scraping_runtime_test"
TEST_RUNTIME_HOST = "127.0.0.1"


class ScrapingConfigurationError(RuntimeError):
    """Safe to display without the original DSN or driver exception."""


def scraping_enabled() -> bool:
    value = os.getenv("SCRAPING_ENABLED", "false").strip().lower()
    if value not in {"1", "0", "true", "false"}:
        raise ScrapingConfigurationError("Invalid SCRAPING_ENABLED")
    return value in {"1", "true"}


@dataclass(frozen=True)
class ScrapingSettings:
    url: URL = field(repr=False)
    expected: str
    environment: str
    writer: bool = False

    @classmethod
    def load_runtime(cls, *, writer: bool = False) -> "ScrapingSettings":
        """Pin local runtime credentials independently of inspection and DDL roles."""
        config = cls.load(writer=writer)
        if config.environment == "test" and (
            config.url.host != TEST_RUNTIME_HOST or config.url.username != TEST_RUNTIME_ROLE
        ):
            raise ScrapingConfigurationError("Expected the dedicated IPv4 scraping test runtime role")
        return config

    @classmethod
    def load(cls, *, writer: bool = False) -> "ScrapingSettings":
        raw = os.getenv("SCRAPING_DATABASE_URL")
        role = os.getenv("SCRAPING_DB_ROLE")
        if role:
            if writer and role != "nav_monitor":
                raise ScrapingConfigurationError("Registry credentials unavailable")
            raw = database_url("nav_registry" if writer else role).render_as_string(hide_password=False)
        if not raw:
            raise ScrapingConfigurationError("SCRAPING_DATABASE_URL is required for scraping")
        profile = os.getenv("SCRAPING_ENVIRONMENT", "test")
        expected = os.getenv("SCRAPING_EXPECTED_DATABASE", "ownbooks_scraping_test" if profile == "test" else "")
        try:
            url = make_url(raw)
            cas = os.getenv("DATABASE_URL")
            protected = {"ownbooks_cas", "postgres", "template0", "template1"}
            if cas:
                protected.add((make_url(cas).database or "").lower())
            valid = (
                profile in {"test", "development", "production"}
                and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", expected)
                and expected not in protected and url.database == expected
                and url.drivername == "postgresql+psycopg" and url.username
                and url.host and "," not in url.host and url.port
                and not url.query and "#" not in raw
                and not os.getenv("PGSERVICE") and not os.getenv("PGHOSTADDR")
            )
            if profile == "test":
                valid = valid and (url.port, expected) == (5432, "ownbooks_scraping_test") and (
                    url.host == "localhost"
                    or (url.host == TEST_RUNTIME_HOST and url.username == TEST_RUNTIME_ROLE)
                )
            elif profile == "production":
                valid = valid and expected != "ownbooks_scraping_test"
        except Exception:
            valid = False
        if not valid:
            raise ScrapingConfigurationError("Invalid or protected scraping database destination")
        return cls(url, expected, profile, writer)
