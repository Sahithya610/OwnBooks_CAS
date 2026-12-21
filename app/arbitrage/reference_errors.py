"""Shared errors for reference NAV lookup contracts."""


class ReferenceNAVConflictError(Exception):
    """Raised when multiple eligible reference sources conflict."""
