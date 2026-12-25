"""Synthetic demonstration helpers; not an approved production validation contract."""

import hashlib
from dataclasses import asdict
from pathlib import Path

from openpyxl import Workbook, load_workbook

from audit_system.validation_round_trip import (
    ProvisionalConfigurationSnapshot,
    TracerProcessorResult,
)

DEMO_DISCLAIMER = "PROTOTIPO / DATOS Y REGLAS SINTÉTICAS / NO APROBADO PARA PRODUCCIÓN"

DEMO_HEADERS = (
    "demo_case_id",
    "demo_observed_value",
    "demo_reference_value",
    "demo_optional_marker",
)

DEMO_ROWS = (
    ("case-match", 10, 10, "present"),
    ("case-difference", 7, 9, "present"),
    ("case-missing-marker", 4, 4, None),
)

DEMO_VALIDATION_IDS = frozenset(
    {
        "demo.stub.values_match",
        "demo.stub.values_differ",
        "demo.stub.optional_marker_present",
    }
)

DEMO_CONFIGURATION = ProvisionalConfigurationSnapshot(
    input_contract_version="demo-stub-input-contract-NOT-APPROVED-v0",
    validation_catalog_version="demo-stub-validation-catalog-NOT-APPROVED-v0",
    processor_version="demo-stub-processor-v0",
)


def generate_demo_workbook(path: Path) -> Path:
    """Create the known synthetic workbook used by the technical demonstration."""

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "DEMO_SYNTHETIC_INPUT"
    worksheet.append((DEMO_DISCLAIMER,))
    worksheet.append(())
    worksheet.append(DEMO_HEADERS)
    for row in DEMO_ROWS:
        worksheet.append(row)
    workbook.save(path)
    return path


def process_demo_workbook(preserved_input: Path) -> TracerProcessorResult:
    """Produce three fixed technical outcomes from the known synthetic workbook."""

    rows = {
        row[0]: row
        for row in list(load_workbook(preserved_input, data_only=False).active.values)[3:]
    }
    match = rows["case-match"]
    difference = rows["case-difference"]
    missing_marker = rows["case-missing-marker"]
    execution_id = preserved_input.parent.name
    input_reference = (Path("inputs") / execution_id / preserved_input.name).as_posix()

    results = [
        {
            "validation_id": "demo.stub.values_match",
            "outcome": "SIN_DISCREPANCIA_OBSERVADA",
            "technical_scope": "Fila sintética case-match, solo columnas demo de valores.",
            "synthetic_evidence": {
                "case_id": match[0],
                "observed_value": match[1],
                "reference_value": match[2],
            },
        },
        {
            "validation_id": "demo.stub.values_differ",
            "outcome": "DISCREPANCIA_OBSERVADA",
            "technical_scope": "Fila sintética case-difference, solo columnas demo de valores.",
            "synthetic_evidence": {
                "case_id": difference[0],
                "observed_value": difference[1],
                "reference_value": difference[2],
            },
        },
        {
            "validation_id": "demo.stub.optional_marker_present",
            "outcome": "NO_EJECUTABLE",
            "technical_scope": ("Fila sintética case-missing-marker, solo demo_optional_marker."),
            "synthetic_evidence": {
                "case_id": missing_marker[0],
                "optional_marker": missing_marker[3],
            },
            "unmet_precondition": (
                "El marcador sintético demo_optional_marker está ausente en case-missing-marker."
            ),
        },
    ]
    payload = {
        "disclaimer": DEMO_DISCLAIMER,
        "demo_schema_version": "demo.stub.result.v0",
        "execution": {"execution_id": execution_id},
        "input": {
            "name": preserved_input.name,
            "preserved_reference": input_reference,
            "sha256": _sha256(preserved_input),
        },
        "provisional_configuration": asdict(DEMO_CONFIGURATION),
        "validation_results": results,
    }
    return TracerProcessorResult(
        accounted_validation_ids=DEMO_VALIDATION_IDS,
        payload=payload,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
