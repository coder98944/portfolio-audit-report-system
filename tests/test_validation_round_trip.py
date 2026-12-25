import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from audit_system.validation_round_trip import (
    ProvisionalConfigurationSnapshot,
    TracerProcessorResult,
    ValidationRoundTrip,
)


def test_completed_stub_execution_and_package_can_be_reopened(tmp_path: Path) -> None:
    workbook_path = tmp_path / "synthetic-round-trip-fixture.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "SyntheticFixture"
    worksheet["A1"] = "round-trip-marker"
    workbook.save(workbook_path)
    original_bytes = workbook_path.read_bytes()

    configuration = ProvisionalConfigurationSnapshot(
        input_contract_version="stub-contract-v0",
        validation_catalog_version="stub-catalog-v0",
        processor_version="stub-processor-v0",
    )

    def stub_processor(preserved_input: Path) -> TracerProcessorResult:
        assert preserved_input.read_bytes() == original_bytes
        return TracerProcessorResult(
            accounted_validation_ids=frozenset({"stub-round-trip-validation"}),
            payload={"stub_result": "round-trip-complete"},
        )

    archive_root = tmp_path / "archive"
    tracer = ValidationRoundTrip(
        archive_root=archive_root,
        configuration_snapshot=configuration,
        expected_validation_ids=frozenset({"stub-round-trip-validation"}),
        processor=stub_processor,
        execution_id_factory=lambda: "execution-001",
        clock=lambda: datetime(2026, 8, 8, 12, 0, tzinfo=UTC),
    )

    completed = tracer.run(workbook_path, initiated_by="internal-auditor-test-id")

    assert completed.execution_id == "execution-001"
    assert completed.status == "COMPLETADA"
    assert completed.input_name == workbook_path.name
    assert completed.input_sha256 == hashlib.sha256(original_bytes).hexdigest()
    assert completed.configuration == configuration
    assert workbook_path.read_bytes() == original_bytes
    assert (archive_root / completed.input_reference).read_bytes() == original_bytes

    reopened = ValidationRoundTrip(
        archive_root=archive_root,
        configuration_snapshot=ProvisionalConfigurationSnapshot(
            input_contract_version="different-active-contract",
            validation_catalog_version="different-active-catalog",
            processor_version="different-active-processor",
        ),
        expected_validation_ids=frozenset({"different-validation"}),
        processor=stub_processor,
    )

    assert reopened.get_execution("execution-001") == completed
    assert reopened.list_executions() == [completed]
    assert reopened.get_package("execution-001").payload == {"stub_result": "round-trip-complete"}


def test_stub_result_cannot_complete_with_missing_validation_accounting(tmp_path: Path) -> None:
    workbook_path = tmp_path / "synthetic-incomplete-fixture.xlsx"
    workbook = Workbook()
    workbook.active["A1"] = "round-trip-marker"
    workbook.save(workbook_path)

    configuration = ProvisionalConfigurationSnapshot(
        input_contract_version="stub-contract-v0",
        validation_catalog_version="stub-catalog-v0",
        processor_version="stub-processor-v0",
    )

    tracer = ValidationRoundTrip(
        archive_root=tmp_path / "archive",
        configuration_snapshot=configuration,
        expected_validation_ids=frozenset({"stub-round-trip-validation"}),
        processor=lambda _: TracerProcessorResult(
            accounted_validation_ids=frozenset(),
            payload={"stub_result": "incomplete"},
        ),
        execution_id_factory=lambda: "execution-incomplete",
    )

    with pytest.raises(ValueError, match="did not account for every expected validation"):
        tracer.run(workbook_path, initiated_by="internal-auditor-test-id")

    assert tracer.get_execution("execution-incomplete").status == "EN_EJECUCIÓN"
    with pytest.raises(LookupError, match="has no completed package"):
        tracer.get_package("execution-incomplete")
