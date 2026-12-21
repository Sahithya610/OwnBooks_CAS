 
from app.output.schemas import CASResponseSchema


def test_empty_cas_response():
    response = CASResponseSchema(
        filename="statement.pdf",
        status="COMPLETED",
        validation_status="VALID",
        is_valid=True,
    )

    assert response.schema_version == "2.0"
    assert response.processing_id is None
    assert response.report_id is None
    assert response.schemes == []
    assert response.errors == []
