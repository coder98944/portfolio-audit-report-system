import hashlib
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from audit_system.demo_report import render_demo_markdown
from audit_system.demo_validation import (
    DEMO_CONFIGURATION,
    DEMO_DISCLAIMER,
    DEMO_VALIDATION_IDS,
    generate_demo_workbook,
    process_demo_workbook,
)
from audit_system.validation_round_trip import (
    ProvisionalConfigurationSnapshot,
    ValidationRoundTrip,
)


def test_demo_execution_is_traceable_and_can_be_reopened(tmp_path: Path) -> None:
    workbook_path = generate_demo_workbook(tmp_path / "DEMO_PROTOTIPO.xlsx")
    original_bytes = workbook_path.read_bytes()
    archive_root = tmp_path / "artifacts"
    instants = iter(
        (
            datetime(2026, 8, 12, 13, 0, tzinfo=UTC),
            datetime(2026, 8, 12, 13, 0, 1, tzinfo=UTC),
        )
    )
    tracer = ValidationRoundTrip(
        archive_root=archive_root,
        configuration_snapshot=DEMO_CONFIGURATION,
        expected_validation_ids=DEMO_VALIDATION_IDS,
        processor=process_demo_workbook,
        execution_id_factory=lambda: "demo-execution-001",
        clock=lambda: next(instants),
    )

    completed = tracer.run(workbook_path, initiated_by="demo-presenter")
    package = tracer.get_package(completed.execution_id)

    assert completed.status == "COMPLETADA"
    assert completed.started_at == datetime(2026, 8, 12, 13, 0, tzinfo=UTC)
    assert completed.finished_at == datetime(2026, 8, 12, 13, 0, 1, tzinfo=UTC)
    assert completed.configuration == DEMO_CONFIGURATION
    assert completed.input_sha256 == hashlib.sha256(original_bytes).hexdigest()
    assert workbook_path.read_bytes() == original_bytes
    assert (archive_root / completed.input_reference).read_bytes() == original_bytes

    assert package.payload["disclaimer"] == DEMO_DISCLAIMER
    assert package.payload["demo_schema_version"] == "demo.stub.result.v0"
    assert package.payload["execution"] == {"execution_id": "demo-execution-001"}
    assert package.payload["input"] == {
        "name": "DEMO_PROTOTIPO.xlsx",
        "preserved_reference": "inputs/demo-execution-001/DEMO_PROTOTIPO.xlsx",
        "sha256": hashlib.sha256(original_bytes).hexdigest(),
    }
    assert package.payload["provisional_configuration"] == {
        "input_contract_version": "demo-stub-input-contract-NOT-APPROVED-v0",
        "validation_catalog_version": "demo-stub-validation-catalog-NOT-APPROVED-v0",
        "processor_version": "demo-stub-processor-v0",
    }

    results = package.payload["validation_results"]
    assert {result["validation_id"] for result in results} == DEMO_VALIDATION_IDS
    assert [result["outcome"] for result in results] == [
        "SIN_DISCREPANCIA_OBSERVADA",
        "DISCREPANCIA_OBSERVADA",
        "NO_EJECUTABLE",
    ]
    assert all(result["technical_scope"] for result in results)
    assert all(result["synthetic_evidence"] for result in results)
    assert results[2]["unmet_precondition"] == (
        "El marcador sintético demo_optional_marker está ausente en case-missing-marker."
    )
    assert "approval" not in package.payload
    assert "incidents" not in package.payload
    assert "limitations" not in package.payload

    reopened = ValidationRoundTrip(
        archive_root=archive_root,
        configuration_snapshot=ProvisionalConfigurationSnapshot(
            input_contract_version="different-active-contract",
            validation_catalog_version="different-active-catalog",
            processor_version="different-active-processor",
        ),
        expected_validation_ids=frozenset({"different-validation"}),
        processor=process_demo_workbook,
    )

    assert reopened.get_execution(completed.execution_id) == completed
    assert reopened.get_package(completed.execution_id) == package
    assert reopened.list_executions() == [completed]


def test_demo_markdown_is_derived_from_archived_execution_and_package(tmp_path: Path) -> None:
    workbook_path = generate_demo_workbook(tmp_path / "DEMO_PROTOTIPO.xlsx")
    instants = iter(
        (
            datetime(2026, 8, 12, 13, 0, tzinfo=UTC),
            datetime(2026, 8, 12, 13, 0, 1, tzinfo=UTC),
        )
    )
    tracer = ValidationRoundTrip(
        archive_root=tmp_path / "artifacts",
        configuration_snapshot=DEMO_CONFIGURATION,
        expected_validation_ids=DEMO_VALIDATION_IDS,
        processor=process_demo_workbook,
        execution_id_factory=lambda: "demo-execution-002",
        clock=lambda: next(instants),
    )
    completed = tracer.run(workbook_path, initiated_by="demo-presenter")

    markdown = render_demo_markdown(completed, tracer.get_package(completed.execution_id))

    assert DEMO_DISCLAIMER in markdown
    assert "demo-execution-002" in markdown
    assert completed.input_sha256 in markdown
    assert "COMPLETADA = ejecución técnica contabilizada" in markdown
    assert "no significa aprobación" in markdown
    assert "contiene tres casos artificiales" in markdown
    assert "Coincidencia sintética" in markdown
    assert "Diferencia sintética" in markdown
    assert "Marcador opcional" in markdown
    assert "Valor observado: 7; referencia sintética: 9." in markdown
    assert "Alcance técnico de la comprobación" in markdown
    assert "```json" not in markdown
    assert '"observed_value"' not in markdown
    assert "Input contract" not in markdown
    assert "Validation catalog" not in markdown


def test_demo_runner_preserves_reports_and_presents_plain_language_history(
    tmp_path: Path,
) -> None:
    artifacts_dir = tmp_path / "demo-artifacts"
    command = [
        sys.executable,
        "scripts/run_demo_validation.py",
        "--artifacts-dir",
        str(artifacts_dir),
    ]

    first = subprocess.run(command, check=True, capture_output=True, text=True)
    second = subprocess.run(command, check=True, capture_output=True, text=True)

    first_id = re.search(r"^- ID: (.+)$", first.stdout, re.MULTILINE).group(1)
    second_id = re.search(r"^- ID: (.+)$", second.stdout, re.MULTILINE).group(1)
    assert first_id != second_id
    first_report = artifacts_dir / first_id / "report.md"
    second_report = artifacts_dir / second_id / "report.md"
    assert first_report.is_file()
    assert second_report.is_file()
    assert first_id in first_report.read_text(encoding="utf-8")
    assert second_id in second_report.read_text(encoding="utf-8")
    assert (artifacts_dir / "archive" / "executions" / f"{first_id}.json").is_file()
    assert (artifacts_dir / "archive" / "executions" / f"{second_id}.json").is_file()

    assert DEMO_DISCLAIMER in second.stdout
    assert "workbook sintético con 3 casos artificiales" in second.stdout
    assert "- Input preservado:" in second.stdout
    assert "- SHA-256:" in second.stdout
    assert "- Validaciones contabilizadas: 3/3" in second.stdout
    assert "- Coincidencia sintética: sin discrepancia observada" in second.stdout
    assert "- Diferencia sintética: discrepancia observada" in second.stdout
    assert "- Marcador opcional: no ejecutable" in second.stdout
    assert "- ejecución recuperable: sí" in second.stdout
    assert "- historial: 2 ejecuciones" in second.stdout
    assert f"- informe: {second_report}" in second.stdout
    assert "No implica aprobación ni auditoría real." in second.stdout
    assert "```json" not in second.stdout
    assert '"validation_results"' not in second.stdout
    assert "Configuración provisional congelada" not in second.stdout
    assert "demo-stub-input-contract" not in second.stdout
    assert (artifacts_dir / "input" / "DEMO_PROTOTIPO_DATOS_SINTETICOS.xlsx").is_file()
