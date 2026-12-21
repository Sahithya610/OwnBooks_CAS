"""Replaceable local data providers for the daily CAS batch workflow."""

from pathlib import Path
from typing import Protocol

from app.services.fund_matcher import load_reference_data


class CASReportsProvider(Protocol):
    def __call__(self) -> list[dict]: ...


class ArbitrageReferenceProvider(Protocol):
    def __call__(self) -> list[dict]: ...


class LocalSyntheticCASReportsProvider:
    """Return supported repository synthetic PDFs as batch report inputs."""

    FIXTURES = (
        "cas_demo", "cas_multi_page", "cas_multiple_folios",
        "cas_opening_balance", "cas_switch_transactions",
        "cas_password_protected",
    )

    def __init__(self, fixtures=None, *, repository_root=None):
        self.root = Path(repository_root or Path(__file__).resolve().parents[2])
        self.fixtures = tuple(fixtures or self.FIXTURES)

    def __call__(self) -> list[dict]:
        reports = []
        for fixture in self.fixtures:
            path = self.root / "data" / "synthetic_cas" / f"{fixture}.pdf"
            if not path.is_file():
                raise FileNotFoundError(f"Synthetic CAS fixture is missing: {path.name}")
            report = {"filename": path.name, "pdf_path": str(path)}
            if fixture == "cas_password_protected":
                from scripts.make_synthetic_cas import PASSWORD
                report["password"] = PASSWORD
            reports.append(report)
        return reports


class LocalArbitrageCSVProvider:
    """Load the bundled synthetic reference CSV once per provider call."""

    def __init__(self, csv_path=None, *, repository_root=None):
        root = Path(repository_root or Path(__file__).resolve().parents[2])
        self.csv_path = Path(csv_path) if csv_path else root / "data" / "sample" / "arbitrage.csv"

    def __call__(self) -> list[dict]:
        return load_reference_data(self.csv_path)


def build_local_daily_scheduler(*, config=None, fixtures=None):
    """Create the default replaceable local-provider daily workflow."""
    from app.scheduler import DailyCASScheduler, SchedulerConfig

    return DailyCASScheduler(
        reports_provider=LocalSyntheticCASReportsProvider(fixtures),
        reference_data_provider=LocalArbitrageCSVProvider(),
        config=config or SchedulerConfig.from_environment(),
    )
