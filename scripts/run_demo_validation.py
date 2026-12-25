"""Run and reopen the provisional synthetic validation demonstration."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from audit_system.demo_report import render_demo_markdown  # noqa: E402
from audit_system.demo_validation import (  # noqa: E402
    DEMO_CONFIGURATION,
    DEMO_DISCLAIMER,
    DEMO_VALIDATION_IDS,
    generate_demo_workbook,
    process_demo_workbook,
)
from audit_system.validation_round_trip import (  # noqa: E402
    ProvisionalConfigurationSnapshot,
    ValidationRoundTrip,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("artifacts/demo"),
        help="Directorio aislado para input generado, archivo histórico y reporte.",
    )
    args = parser.parse_args()
    artifacts_dir = args.artifacts_dir
    workbook_path = artifacts_dir / "input" / "DEMO_PROTOTIPO_DATOS_SINTETICOS.xlsx"
    if not workbook_path.exists():
        generate_demo_workbook(workbook_path)

    archive_root = artifacts_dir / "archive"
    tracer = ValidationRoundTrip(
        archive_root=archive_root,
        configuration_snapshot=DEMO_CONFIGURATION,
        expected_validation_ids=DEMO_VALIDATION_IDS,
        processor=process_demo_workbook,
    )
    completed = tracer.run(workbook_path, initiated_by="demo-presenter")
    package = tracer.get_package(completed.execution_id)
    markdown = render_demo_markdown(completed, package)
    report_path = artifacts_dir / completed.execution_id / "report.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(markdown, encoding="utf-8")

    print(DEMO_DISCLAIMER)
    del tracer
    reopened_tracer = ValidationRoundTrip(
        archive_root=archive_root,
        configuration_snapshot=ProvisionalConfigurationSnapshot(
            input_contract_version="demo-later-active-contract",
            validation_catalog_version="demo-later-active-catalog",
            processor_version="demo-later-active-processor",
        ),
        expected_validation_ids=frozenset({"demo.later.validation"}),
        processor=process_demo_workbook,
    )
    reopened = reopened_tracer.get_execution(completed.execution_id)
    reopened_package = reopened_tracer.get_package(completed.execution_id)
    history = reopened_tracer.list_executions()
    recoverable = reopened == completed and reopened_package == package
    history_label = "ejecución" if len(history) == 1 else "ejecuciones"

    print("\nEntrada:")
    print("- workbook sintético con 3 casos artificiales:")
    print("  - coincidencia;")
    print("  - diferencia;")
    print("  - marcador ausente.")
    print("\nEjecución:")
    print(f"- ID: {completed.execution_id}")
    print(f"- Input preservado: {completed.input_reference}")
    print(f"- SHA-256: {completed.input_sha256}")
    print("- Validaciones contabilizadas: 3/3")
    print("\nResultados:")
    print("- Coincidencia sintética: sin discrepancia observada")
    print("- Diferencia sintética: discrepancia observada")
    print("- Marcador opcional: no ejecutable")
    print("\nTrazabilidad:")
    print(f"- ejecución recuperable: {'sí' if recoverable else 'no'}")
    print(f"- historial: {len(history)} {history_label}")
    print(f"- informe: {report_path}")
    print("\nAclaración:")
    print("COMPLETADA significa únicamente ejecución técnica contabilizada.")
    print("No implica aprobación ni auditoría real.")


if __name__ == "__main__":
    main()
