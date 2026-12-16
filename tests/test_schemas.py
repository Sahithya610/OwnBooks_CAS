 
from app.output.schemas import CASResponseSchema


def test_empty_cas_response():
    response = CASResponseSchema(
        processing_id="p-001",
        report_id="r-001",
        processing_date="2026-12-15T10:00:00Z",
        investor_ref="inv_demo_01",
        status="COMPLETED",
    )

    assert response.schema_version == "1.0"
    assert response.schemes == []
    assert response.errors == []
