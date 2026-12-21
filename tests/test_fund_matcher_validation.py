from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.fund_matcher import (
    InvalidCASDataError,
    ReferenceDataError,
    build_reference_index,
    load_reference_data,
    match_funds,
)


def _scheme(*, isin="CAS-UNKNOWN", nav=10.0, transactions=None):
    return {
        "isin": isin,
        "scheme_name": "Example CAS Scheme",
        "folio": "FOL-1",
        "nav": nav,
        "opening_units": 0,
        "closing_units": 0,
        "valuation": 0,
        "transactions": [] if transactions is None else transactions,
    }


@pytest.mark.parametrize(
    "cas_data,message",
    [
        (None, "CAS data must be a dictionary"),
        ([], "CAS data must be a dictionary"),
        ({}, "missing the 'schemes' list"),
        ({"schemes": None}, "'schemes' must be a list"),
        ({"schemes": {}}, "'schemes' must be a list"),
        ({"schemes": [None]}, "CAS scheme 1 must be a dictionary"),
        ({"schemes": [{"isin": 123}]}, "field 'isin' must be a string or null"),
        ({"schemes": [_scheme(transactions="invalid")]}, "'transactions' must be a list"),
        ({"schemes": [_scheme(transactions=[None])]}, "transaction 1 must be a dictionary"),
        ({"schemes": [_scheme(transactions=[{"type": 7}])]}, "field 'type' must be a string"),
        ({"schemes": [_scheme(transactions=[{"type": "Purchase", "date": 7}])]}, "field 'date' must be a string"),
    ],
)
def test_malformed_cas_input_is_rejected(cas_data, message):
    with pytest.raises(InvalidCASDataError, match=message):
        match_funds(cas_data, reference_data=[])


@pytest.mark.parametrize("nav", [None, "not-a-number", 0, -1, float("nan"), float("inf"), True])
def test_invalid_cas_nav_is_rejected_even_when_isin_would_be_unmatched(nav):
    cas_data = {"schemes": [_scheme(isin="CAS-NOT-IN-REFERENCE", nav=nav)]}
    with pytest.raises(InvalidCASDataError, match="field 'nav'"):
        match_funds(cas_data, reference_data=[{"isin": "REF-001", "nav": 10}])


@pytest.mark.parametrize(
    "reference_data,message",
    [
        (None, "Reference data must be a list"),
        ({"isin": "REF-001", "nav": 10}, "Reference data must be a list"),
        ([None], "record 1 must be a dictionary"),
        ([{"nav": 10}], "missing required field.*isin"),
        ([{"isin": "REF-001"}], "missing required field.*nav"),
        ([{"isin": 123, "nav": 10}], "field 'isin' must be a string"),
        ([{"isin": "", "nav": 10}], "empty ISIN"),
        ([{"isin": "REF-001", "nav": "bad"}], "invalid NAV"),
        ([{"isin": "REF-001", "nav": 0}], "invalid NAV"),
        ([{"isin": "REF-001", "nav": float("nan")}], "invalid NAV"),
        ([{"isin": "REF-001", "nav": True}], "invalid NAV"),
        ([{"ISIN": "REF-001", " isin ": "REF-002", "nav": 10}], "duplicate or empty field names"),
        ([{"isin": "ref-001", "nav": 10}, {"isin": " REF-001 ", "nav": 11}], "Duplicate ISIN"),
    ],
)
def test_malformed_reference_records_are_rejected(reference_data, message):
    with pytest.raises(ReferenceDataError, match=message):
        build_reference_index(reference_data)


def test_missing_reference_csv_is_reported_as_reference_data_error(tmp_path):
    with pytest.raises(ReferenceDataError, match="does not exist"):
        load_reference_data(tmp_path / "missing.csv")


def test_unreadable_reference_csv_is_reported_as_reference_data_error(tmp_path, monkeypatch):
    csv_path = tmp_path / "locked.csv"
    csv_path.write_text("isin,nav\nREF-001,10\n", encoding="utf-8")
    original_open = Path.open

    def deny_target(self, *args, **kwargs):
        if self == csv_path:
            raise PermissionError("private system path")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_target)
    with pytest.raises(ReferenceDataError, match="Unable to read reference CSV"):
        load_reference_data(csv_path)


@pytest.mark.parametrize(
    "csv_text,message",
    [
        ("scheme,price\nFund,10\n", "missing required column"),
        ("isin, ISIN,nav\nREF-001,REF-002,10\n", "duplicate headers"),
        ("isin,nav\nREF-001,10,extra\n", "Malformed CSV row"),
        ('isin,nav\n"REF-001,10\n', "Unable to read reference CSV"),
        ("isin,nav\n", "no valid fund records"),
    ],
)
def test_malformed_reference_csv_is_reported(tmp_path, csv_text, message):
    csv_path = tmp_path / "malformed.csv"
    csv_path.write_text(csv_text, encoding="utf-8")
    with pytest.raises(ReferenceDataError, match=message):
        load_reference_data(csv_path)


def test_upload_hides_reference_failure_details_and_skips_downstream(
    tmp_path, monkeypatch
):
    import app.main as api
    from app.services import cas_processor
    from scripts.make_synthetic_cas import generate_dataset

    pdf_path = next(
        pdf for pdf, _ in generate_dataset(tmp_path)
        if pdf.stem == "cas_demo"
    )

    def reference_failure(_cas_data):
        raise ReferenceDataError("Unable to read C:\\private\\internal\\arbitrage.csv")

    def downstream_must_not_run(*args, **kwargs):
        pytest.fail("Downstream analysis ran after a reference data failure")

    monkeypatch.setattr(cas_processor, "match_funds", reference_failure)
    monkeypatch.setattr(cas_processor, "analyze_transactions", downstream_must_not_run)
    monkeypatch.setattr(cas_processor, "identify_switch_candidates", downstream_must_not_run)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": (pdf_path.name, pdf_path.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Fund reference data is unavailable or invalid"
    }
    assert "private" not in response.text
    assert "arbitrage.csv" not in response.text
