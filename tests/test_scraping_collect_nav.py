"""Offline CLI boundaries. No database, network or fabricated NAV rows."""

import sys
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from app.scraping import collect_nav as cli


@pytest.fixture
def command(monkeypatch):
    db = Mock()
    monkeypatch.setattr(cli, "preflight", lambda: db)
    monkeypatch.setattr(cli, "dispose_scraping_database", Mock())
    monkeypatch.setattr(sys, "argv", ["collect_nav", "--provider", "mfnav"])
    target = cli.ScrapeTarget(id=uuid4(), website_url=cli.LATEST_URL, is_active=True, domain="mfnav.in")
    session = db.sessions.return_value = MagicMock()
    session.__enter__.return_value.scalars.return_value.all.return_value = [target]
    return db, target


def test_existing_registration_does_not_collect(command, monkeypatch):
    db, _ = command
    sys.argv.append("--register-only")
    registry = Mock()
    registry.return_value.register.side_effect = cli.DuplicateURL
    db.sessions.begin.return_value = db.sessions.return_value
    monkeypatch.setattr(cli, "WebsiteRegistry", registry)
    worker = Mock()
    monkeypatch.setattr(cli, "ScrapeWorker", worker)
    assert cli.main() == 0
    assert registry.return_value.register.call_args.args[0].website_url == cli.LATEST_URL
    worker.assert_not_called()


def test_inactive_target_stops_before_fetch(command, monkeypatch):
    _, target = command
    target.is_active = False
    fetcher = Mock()
    monkeypatch.setattr(cli, "HTTPFetcher", fetcher)
    assert cli.main() == 1
    fetcher.assert_not_called()


def test_no_success_when_readback_is_empty(command, capsys):
    db, target = command
    db.sessions.return_value.__enter__.return_value.execute.return_value.one.return_value = (
        0, 0, None, None, None
    )
    with pytest.raises(cli.CollectionError):
        cli.print_summary(db, target.id, cli.RunResult(uuid4(), "SUCCESS", 200, 1))
    assert "Status: SUCCESS" not in capsys.readouterr().out
