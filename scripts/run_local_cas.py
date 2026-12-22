"""Explicit, loopback-only Uvicorn launcher for the bundled synthetic CAS files."""

import argparse
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path

import uvicorn
from fastapi import HTTPException, Request, UploadFile


FIXTURES = Path(__file__).resolve().parents[1] / "data" / "synthetic_cas"
ACCOUNTS = {"A": "LOCAL-SYNTHETIC-A", "B": "LOCAL-SYNTHETIC-B"}


def synthetic_provider(account: str):
    """Only the process operator selects an account. Never use request identity."""
    reference = ACCOUNTS[account]
    fixtures = {
        path.name: sha256(path.read_bytes()).digest()
        for path in FIXTURES.glob("cas_*.pdf")
        if path.with_suffix(".expected.json").is_file()
    }
    if not fixtures:
        raise RuntimeError("Bundled synthetic fixtures are required")

    async def provider(request: Request, file: UploadFile):
        if not request.client or request.client.host != "127.0.0.1":
            raise HTTPException(403, "Local synthetic uploads only")
        if request.url.hostname not in {"127.0.0.1", "localhost"}:
            raise HTTPException(403, "Local synthetic uploads only")
        digest = sha256()
        while chunk := await file.read(65536):
            digest.update(chunk)
        await file.seek(0)
        if fixtures.get(file.filename) != digest.digest():
            raise HTTPException(403, "Choose an unchanged bundled synthetic PDF")
        return lambda request: reference

    return provider


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic-account", required=True, choices=ACCOUNTS)
    args = parser.parse_args()

    from sqlalchemy import text

    from app import main as api
    from app.db.session import engine

    if not api.settings.PERSISTENT_UPLOADS_ENABLED:
        parser.error("Set PERSISTENT_UPLOADS_ENABLED=true in the local .env")
    if engine.dialect.name != "postgresql" or engine.url.host not in {
        "localhost", "127.0.0.1", "::1"
    }:
        parser.error("Synthetic uploads require local PostgreSQL")
    with engine.connect() as connection:
        address = connection.scalar(text("SELECT inet_server_addr()"))
        if not address or not ip_address(str(address)).is_loopback:
            parser.error("Refusing a non-loopback database")

    # The production ASGI import never installs this override.
    api.app.dependency_overrides[api.get_trusted_investor_ref_provider] = (
        synthetic_provider(args.synthetic_account)
    )
    uvicorn.run(api.app, host="127.0.0.1", port=8010, proxy_headers=False)


if __name__ == "__main__":
    main()
