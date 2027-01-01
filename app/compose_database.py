"""Compose-only database bindings. Never expose passwords in Compose interpolation."""

import os
from pathlib import Path

from sqlalchemy.engine import URL


def password(name: str) -> str:
    value = (Path("/run/secrets") / name).read_text(encoding="utf-8").rstrip("\r\n")
    if not value or any(c in value for c in "\r\n\x00"):
        raise ValueError("Invalid database secret file")
    return value


def database_url(role: str) -> URL:
    if role not in {"cas_runtime", "cas_migrate", "nav_monitor", "nav_registry",
                    "nav_runtime", "nav_migrate"}:
        raise ValueError("Invalid database role")
    nav = role.startswith("nav_")
    return URL.create(
        "postgresql+psycopg", username=role, password=password(role),
        host="scraping-db" if nav else "db", port=5432,
        database=os.environ["SCRAPING_EXPECTED_DATABASE" if nav else "POSTGRES_DB"],
        query={} if nav else {"sslmode": os.environ.get("CAS_SSLMODE", "prefer")},
    )
