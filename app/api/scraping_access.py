"""PMS authorization boundary shared by both scraping router mounts."""

import logging
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

logger = logging.getLogger("ownbooks.registry.audit")


@dataclass(frozen=True)
class ScrapingAccess:
    """Only a trusted host may grant these independent capabilities."""

    monitor: bool = False
    administer_registry: bool = False


def trusted_scraping_access(request: Request) -> ScrapingAccess | None:
    """PMS must authenticate and authorize the request. No client identity fallback."""
    return None


def require_access(access: ScrapingAccess | None, *, write: bool) -> None:
    if not isinstance(access, ScrapingAccess):
        raise HTTPException(401, "Authentication required")
    if (access.administer_registry if write else access.monitor) is not True:
        raise HTTPException(403, "Permission denied")


def monitoring_access(access: ScrapingAccess | None = Depends(trusted_scraping_access)):
    require_access(access, write=False)


def registry_access(request: Request, access: ScrapingAccess | None = Depends(trusted_scraping_access)):
    # The function-scoped dependency exits after get_registry commits or rolls back.
    if request.method == "GET":
        require_access(access, write=False)
        yield
        return

    action = {"POST": "register", "PUT": "update", "PATCH": "status"}.get(request.method, "unknown")
    outcome = "denied"
    try:
        require_access(access, write=True)
        outcome = "failed"
        yield
        outcome = "committed"
    finally:
        # Fixed vocabulary only. Do not include request paths, IDs, payloads or credentials.
        logger.warning("registry %s %s", action, outcome, extra={
            "event": "registry_admin", "trigger": action, "status": outcome,
        })
