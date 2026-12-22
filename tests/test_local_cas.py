"""The local launcher accepts only synthetic fixtures and server-side identity."""

import pytest
from fastapi.testclient import TestClient

from app import main as api
from scripts.run_local_cas import FIXTURES, synthetic_provider


def test_local_launcher_import_does_not_install_identity():
    assert api.get_trusted_investor_ref_provider() is None
    assert api.get_trusted_investor_ref_provider not in api.app.dependency_overrides


@pytest.mark.parametrize("client_host,altered", [
    ("127.0.0.1", False),
    ("127.0.0.1", True),
    ("192.0.2.1", False),
])
def test_local_identity_ignores_client_input(monkeypatch, client_host, altered):
    monkeypatch.setattr(api.settings, "PERSISTENT_UPLOADS_ENABLED", True)
    overrides = api.app.dependency_overrides
    monkeypatch.setitem(overrides, api.get_trusted_investor_ref_provider, synthetic_provider("A"))
    monkeypatch.setitem(overrides, api.get_database_job_store_factory, lambda: object)
    identities = []

    def batch(reports, *, report_values_provider, **kwargs):
        values = report_values_provider(reports[0], "a" * 64)
        identities.append(values["investor_ref"])
        return {"results": [{"status": "success", "result": {
            "filename": "cas_demo.pdf", "cas_data": {"schemes": []}, "is_valid": True,
        }}]}

    monkeypatch.setattr(api, "process_cas_batch", batch)
    pdf = FIXTURES / "cas_demo.pdf"
    content = pdf.read_bytes() + (b"changed" if altered else b"")
    with TestClient(api.app, base_url="http://127.0.0.1", client=(client_host, 1234)) as client:
        response = client.post(
            "/reports/upload",
            files={"file": (pdf.name, content, "application/pdf")},
            headers={"X-Investor-Ref": "LOCAL-SYNTHETIC-B"},
            data={"investor_ref": "LOCAL-SYNTHETIC-B"},
        )
    if altered or client_host != "127.0.0.1":
        assert response.status_code == 403
        assert identities == []
    else:
        assert response.status_code == 200
        assert identities == ["LOCAL-SYNTHETIC-A"]
        assert response.json()["investor_ref"] == "LOCAL-SYNTHETIC-A"
