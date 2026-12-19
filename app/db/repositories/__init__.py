"""Focused data access helpers for CAS persistence."""

from app.db.repositories.arbitrage_fund import ArbitrageFundRepository
from app.db.repositories.holding import HoldingRepository
from app.db.repositories.job import JobRepository
from app.db.repositories.report import ReportRepository
from app.db.repositories.result import ResultRepository
from app.db.repositories.transaction import TransactionRepository

__all__ = [
    "ArbitrageFundRepository",
    "HoldingRepository",
    "JobRepository",
    "ReportRepository",
    "ResultRepository",
    "TransactionRepository",
]
