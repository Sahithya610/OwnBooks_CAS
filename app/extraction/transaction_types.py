"""Canonical classifications for CAS transaction labels."""

import re


_ALIASES = {
    "purchase": "purchase",
    "redemption": "redemption",
    "sip": "sip",
    "systematicinvestmentplan": "sip",
    "switchin": "switch_in",
    "switchout": "switch_out",
}


def canonical_transaction_type(transaction_type):
    """Map spacing and punctuation variants while leaving parsed labels intact."""
    if not isinstance(transaction_type, str):
        return None
    normalized = re.sub(r"[^a-z]", "", transaction_type.casefold())
    return _ALIASES.get(normalized)
