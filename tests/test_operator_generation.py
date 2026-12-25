from datetime import date, time
from pathlib import Path

import pytest

from audit_system.operator_generation import (
    IN_STORE_TRACKING,
    InvalidOperatorGenerationRequest,
    OperatorEventPeriod,
    OperatorGenerationRequest,
)


def test_operator_generation_request_preserves_declared_facts_and_fixed_product(
    tmp_path: Path,
) -> None:
    request = OperatorGenerationRequest(
        workbook_reference=tmp_path / "audit.xlsx",
        store="Tienda Centro",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="Analista QA",
        prepared_by="Operador Reporte",
        reporting_readiness_declared=True,
        requested_variant="executive",
    )

    assert request.product_service == IN_STORE_TRACKING
    assert request.store == "Tienda Centro"
    assert request.assignment_date.isoformat() == "2026-08-29"
    assert request.client is None
    assert request.event_period is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"store": " "},
        {"responsible_auditor": ""},
        {"prepared_by": ""},
        {"reporting_readiness_declared": False},
        {"requested_variant": "experimental"},
        {"workbook_reference": Path("audit.csv")},
    ],
)
def test_operator_generation_request_rejects_incomplete_or_unsupported_values(
    overrides: dict[str, object],
) -> None:
    values = {
        "workbook_reference": Path("audit.xlsx"),
        "store": "Tienda",
        "assignment_date": date(2026, 8, 29),
        "responsible_auditor": "QA",
        "prepared_by": "QA",
        "reporting_readiness_declared": True,
        "requested_variant": "executive",
    }
    values.update(overrides)

    with pytest.raises(InvalidOperatorGenerationRequest):
        OperatorGenerationRequest(**values)


def test_product_is_fixed_and_cannot_be_supplied_by_the_caller() -> None:
    with pytest.raises(TypeError):
        OperatorGenerationRequest(
            workbook_reference=Path("audit.xlsx"),
            store="Tienda",
            assignment_date=date(2026, 8, 29),
            responsible_auditor="QA",
            prepared_by="QA",
            reporting_readiness_declared=True,
            requested_variant="executive",
            product_service="Other",  # type: ignore[call-arg]
        )


def test_optional_context_is_preserved_only_when_declared() -> None:
    request = OperatorGenerationRequest(
        workbook_reference=Path("audit.xlsx"),
        store="Tienda",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="QA",
        prepared_by="Operador",
        reporting_readiness_declared=True,
        requested_variant="technical",
        client="Cliente",
        event_period=OperatorEventPeriod(
            event_date=date(2026, 8, 28),
            start_time=time(9, 0),
            end_time=time(10, 0),
            timezone="America/Santiago",
        ),
        reason="Revisión rutinaria",
        declared_scope="100 eventos",
        task_reference="TASK-42",
    )

    metadata = request.processing_metadata()

    assert metadata["cliente"] == "Cliente"
    assert metadata["fecha de eventos"] == "2026-08-28"
    assert metadata["hora inicio de eventos"] == "09:00:00"
    assert metadata["hora fin de eventos"] == "10:00:00"
    assert metadata["timezone de eventos"] == "America/Santiago"
    assert metadata["reporting readiness declared"] == "true"
    assert "revisado por" not in metadata


def test_blank_optional_context_remains_absent() -> None:
    request = OperatorGenerationRequest(
        workbook_reference=Path("audit.xlsx"),
        store="Tienda",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="QA",
        prepared_by="QA",
        reporting_readiness_declared=True,
        requested_variant="executive",
        client="  ",
        reason="",
    )

    assert request.declared_facts().client is None
    assert request.declared_facts().reason is None
    assert "cliente" not in request.processing_metadata()
