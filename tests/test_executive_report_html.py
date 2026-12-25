import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from audit_system.completed_audit_report import extract_completed_audit
from audit_system.executive_report_html import (
    _compliance_badge,
    _curate_action_plan,
    _generate_executive_summary_paragraphs,
    _qualitative_evaluation,
    render_executive_report_html,
)
from tests.test_completed_audit_report import _build_completed_audit


def _report(tmp_path: Path):
    return extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )


def test_executive_report_is_a_six_page_letter_composition(tmp_path: Path) -> None:
    html = render_executive_report_html(_report(tmp_path))

    assert html.count('<section class="page') == 6
    assert "size: Letter portrait" in html
    assert "width: 8.5in" in html
    assert "height: 11in" in html
    assert "box.clientHeight / content.scrollHeight" in html
    for page_number in range(2, 7):
        assert f"{page_number} de 6" in html
        assert "Informe demostrativo · Audit Report System" in html


def test_cover_uses_neutral_demo_identity(
    tmp_path: Path,
) -> None:
    html = render_executive_report_html(
        _report(tmp_path),
        {"Cliente": "Cliente sintético", "Tienda": "Tienda sintética"},
    )
    cover = html[: html.index("RESULTADOS ACTUALES")]

    assert 'aria-label="Audit Report System"' in cover
    assert "PORTFOLIO" in cover
    assert "DEMO" in cover
    assert "AUDITORÍA DE PRECISIÓN DE DATOS" in cover
    assert "Informe de Auditoría" in cover
    assert (
        "Evaluar la precisión de los datos generados por los sensores instalados en la tienda."
    ) in cover
    assert 'class="precision-hero"' in cover
    assert "data:image/png;base64," not in cover
    assert 'class="demo-banner"' in cover
    assert "<span>Cliente</span><strong>Cliente sintético</strong>" in cover


def test_executive_report_uses_dynamic_values_and_safe_metadata(tmp_path: Path) -> None:
    html = render_executive_report_html(
        _report(tmp_path),
        {"Cliente": "Cliente <Seguro>", "Periodo": "Q1 & Q2"},
    )

    assert "Se procesaron 3 filas auditadas distribuidas en 2 secciones." in html
    assert "66,67%" in html
    assert "(2 de 3)" in html
    assert "2 de 3 eventos correctos" in html
    assert "Cliente &lt;Seguro&gt;" in html
    assert "Q1 &amp; Q2" in html
    assert "Cliente <Seguro>" not in html
    assert html.count("Información pendiente") >= 5
    assert (
        "Resultados reproducidos desde las filas auditadas detectadas. "
        "No se presentan como KPI/SLA oficial."
    ) in html


def test_page_two_presents_event_compliance_methodology_and_action_plan(
    tmp_path: Path,
) -> None:
    html = render_executive_report_html(_report(tmp_path))

    assert "precisión consolidada de eventos" in html.lower()
    assert "No cumple" in html
    assert "Cobertura Identity" in html
    assert "Precisión de género" in html
    assert "Precisión de edad" in html
    assert "EVENTOS" in html
    assert "DÉFICIT" in html
    assert "CAUSA" in html
    assert "sin Identity" in html
    assert "con discrepancia" in html
    assert "fuera de rango" in html
    assert "Plan de acción" in html
    assert "Verde" in html
    assert "Amarillo" in html
    assert "Rojo" in html
    assert "SECTION_01" in html
    assert "SENSITIVE OBSERVATION ALPHA" in html


def test_executive_report_presents_units_fractional_metrics_and_consolidated_totals(
    tmp_path: Path,
) -> None:
    html = render_executive_report_html(_report(tmp_path))

    assert "<th>Unidad</th>" in html
    assert "50,00%<br><small>1 / 2</small>" in html
    assert "100,00%<br><small>1 / 1</small>" in html
    assert "<tfoot>" in html
    assert "Total consolidado" in html
    assert "66,67%<br><small>2 / 3</small>" in html
    assert "SENSITIVE OBSERVATION ALPHA" in html


def test_executive_report_has_a_dedicated_event_results_page(tmp_path: Path) -> None:
    html = render_executive_report_html(_report(tmp_path))

    assert "Resultado de la auditoría de precisión de datos" in html
    assert "eventos" in html
    assert (
        "En esta sección se evalúa la capacidad de cada sensor para registrar correctamente "
        "las entradas y salidas de personas, verificando la precisión de los conteos obtenidos."
    ) in html
    assert "<th>Auditoría Actual</th>" in html
    assert "<th>Auditoría Anterior</th>" not in html
    assert "<th>Evaluación</th>" in html
    assert "<th>Observación</th>" in html
    assert "Excelente" in html
    assert "Deficiente" in html
    assert (
        "La precisión de eventos presenta estado No cumple con 2 de 3 eventos correctos (66,67%); "
        "las principales zonas deficientes son SENSITIVE-ZONE-A."
    ) in html
    assert "Conclusiones de esta sección:" in html
    assert "Requiere plan de acción" in html


def test_executive_report_includes_previous_audit_column_when_history_available(
    tmp_path: Path,
) -> None:
    from unittest.mock import MagicMock

    mock_section = MagicMock()
    mock_section.section_id = "SEC_01"
    mock_section.zone_name = "Zona 1"
    mock_section.reviewed_rows = 10
    mock_section.event.bien = 9
    mock_section.event.bien_percentage = 90.0
    mock_section.gender.bien = 8
    mock_section.gender.bien_percentage = 80.0
    mock_section.age.bien = 8
    mock_section.age.bien_percentage = 80.0
    mock_section.identity_available = 9
    mock_section.identity_percentage = 90.0
    mock_section.observation_notes = ("Nota",)
    mock_section.previous_audit = "85,00%"

    mock_current = MagicMock()
    mock_current.reviewed_rows = 10
    mock_current.section_count = 1
    mock_current.global_metrics.event.bien = 9
    mock_current.global_metrics.event.bien_percentage = 90.0
    mock_current.global_metrics.gender.bien = 8
    mock_current.global_metrics.gender.bien_percentage = 80.0
    mock_current.global_metrics.age.bien = 8
    mock_current.global_metrics.age.bien_percentage = 80.0
    mock_current.identity_available = 9
    mock_current.identity_percentage = 90.0
    mock_current.section_metrics = (mock_section,)

    mock_report = MagicMock()
    mock_report.current_audit = mock_current
    mock_report.source.extracted_at = datetime(2042, 1, 2, tzinfo=UTC)
    mock_report.source.source_sha256 = "dummy-sha"
    mock_report.provenance = ()
    mock_report.warnings = ()
    mock_report.warning_counts = ()

    html = render_executive_report_html(mock_report)
    assert "<th>Auditoría Anterior</th>" in html
    assert "85,00%" in html


@pytest.mark.parametrize(
    ("percentage", "expected"),
    (
        (100.0, "Excelente"),
        (98.0, "Excelente"),
        (97.99, "Bueno"),
        (90.0, "Bueno"),
        (89.99, "Deficiente"),
    ),
)
def test_event_evaluation_uses_demo_thresholds(
    percentage: float,
    expected: str,
) -> None:
    assert _qualitative_evaluation(percentage)["label"] == expected


@pytest.mark.parametrize(
    ("metric", "percentage", "expected"),
    (
        ("event", 90.0, "Cumple"),
        ("event", 89.99, "No cumple"),
        ("identity", 90.0, "Cumple"),
        ("identity", 89.99, "No cumple"),
        ("gender", 90.0, "Cumple"),
        ("gender", 89.99, "No cumple"),
        ("age", 90.0, "Cumple"),
        ("age", 89.99, "No cumple"),
    ),
)
def test_compliance_badges_use_demo_thresholds(
    metric: str,
    percentage: float,
    expected: str,
) -> None:
    assert _compliance_badge(metric, percentage)["label"] == expected


def test_executive_report_has_a_dedicated_demographic_results_page(tmp_path: Path) -> None:
    html = render_executive_report_html(_report(tmp_path))

    assert "Resultado de la auditoría de precisión de datos" in html
    assert "reconocimiento de identidad, género y edad" in html
    assert (
        "En esta sección se evalúa la capacidad de cada sensor para identificar y "
        "reconocer correctamente a las personas, verificando la precisión de los "
        "conteos de tráfico único obtenidos."
    ) in html
    assert "<th>Precisión Identity</th>" in html
    assert "<th>Precisión Género</th>" in html
    assert "<th>Precisión Edad</th>" in html
    assert "Identity: Mejora Desempeño" in html
    assert "Género: Mejora Desempeño" in html
    assert "Edad: Mejora Desempeño" in html
    assert (
        "La cobertura Identity presenta estado No cumple con 2 de 3 eventos (66,67%), "
        "y la precisión de género presenta estado No cumple con 2 de 3 eventos (66,67%). "
        "La precisión de edad no cumple con 2 de 3 eventos (66,67%), "
        "con brechas especialmente marcadas en SENSITIVE-ZONE-A."
    ) in html
    assert "Conclusiones de esta sección:" in html


def test_executive_report_presents_safe_motivo_or_pending_value(tmp_path: Path) -> None:
    report = _report(tmp_path)

    supplied_html = render_executive_report_html(
        report,
        {"motivo": "Validación <periódica> & control"},
    )
    missing_html = render_executive_report_html(report)

    assert "Motivo" in supplied_html
    assert "Validación &lt;periódica&gt; &amp; control" in supplied_html
    assert "Validación <periódica> & control" not in supplied_html
    assert "<span>Motivo</span><strong>Información pendiente</strong>" in missing_html


def test_operator_marker_alone_does_not_reinterpret_legacy_metadata(tmp_path: Path) -> None:
    html = render_executive_report_html(
        _report(tmp_path),
        {"reporting readiness declared": "true"},
    )

    assert "<span>Cliente</span>" in html
    assert "<span>Auditor / elaborado por</span>" in html


def test_executive_report_presents_compliance_and_factual_warning_counts(
    tmp_path: Path,
) -> None:
    report = _report(tmp_path)
    html = render_executive_report_html(report)

    labels = {
        "STORED_METRIC_DIFFERENCE": "Diferencias en métricas almacenadas",
        "FORMULA_VARIANT": "Variantes de fórmula",
        "STORED_VALUE_UNAVAILABLE": "Valores almacenados no disponibles",
        "MANUAL_SUMMARY_VALUE": "Resúmenes con valores manuales",
        "SUMMARY_ABSENT": "Resúmenes ausentes",
    }
    for code, label in labels.items():
        expected = sum(warning.code == code for warning in report.warnings)
        assert f"{label}</span><strong>{expected}</strong>" in html

    assert "No cumple" in html
    assert "Crítico" not in html
    assert html.count("SLA") == 1
    assert "STORED_METRIC_DIFFERENCE" not in html[: html.index("FICHA TÉCNICA")]
    assert (
        "Estas advertencias identifican situaciones para revisión y no representan "
        "automáticamente errores de auditoría."
    ) in html


def test_executive_report_preserves_traceability_without_row_identifiers(
    tmp_path: Path,
) -> None:
    report = _report(tmp_path)
    html = render_executive_report_html(report)

    assert report.source.filename not in html
    assert report.source.extracted_at.isoformat() in html
    assert report.source.sha256 in html
    assert report.provenance[0] in html
    assert "Base de cálculo" in html
    assert "Cobertura Identity" in html
    assert "SECTION_01" in html
    assert "SENSITIVE OBSERVATION ALPHA" in html
    for sensitive in ("SENSITIVE-TRACK", "SENSITIVE-IDENTITY", "OBSERVATION_01"):
        assert sensitive not in html


def test_page_six_presents_store_and_sensor_technical_sheets(tmp_path: Path) -> None:
    report = _report(tmp_path)
    html = render_executive_report_html(
        report,
        {
            "Cliente": "Cliente Sintético",
            "Tienda": "Tienda Sintética",
            "Periodo": "Q1 2042",
        },
    )

    assert "Ficha técnica tienda" in html
    assert "Cliente Sintético" in html
    assert "Tienda Sintética" in html
    assert "Q1 2042" in html
    assert "Total eventos" in html
    assert "Fuente de datos" in html
    assert "Ground truth" in html
    assert "Ficha técnica sensores" in html
    for heading in ("N°", "Unidad", "Nomenclatura", "idSensor", "Modelo"):
        assert f"<th>{heading}</th>" in html
    assert "SENSITIVE-ZONE-A" in html
    assert "SENSITIVE-SENSOR" in html
    assert report.source.sha256 in html
    assert "Detalle completo de advertencias técnicas" in html


def test_page_six_composes_declared_event_period_when_period_is_absent(
    tmp_path: Path,
) -> None:
    html = render_executive_report_html(
        _report(tmp_path),
        {
            "fecha de eventos": "2042-03-04",
            "hora inicio de eventos": "09:15",
            "hora fin de eventos": "18:45",
            "timezone de eventos": "America/Santiago",
        },
    )

    assert "2042-03-04 · 09:15 · 18:45 · America/Santiago" in html


def test_cli_selects_executive_template_and_keeps_technical_as_default(
    tmp_path: Path,
) -> None:
    workbook = _build_completed_audit(tmp_path / "completed-audit.xlsx")
    technical_root = tmp_path / "technical"
    executive_root = tmp_path / "executive"
    base_command = [sys.executable, "scripts/run_completed_audit_report.py", str(workbook)]

    subprocess.run(
        [*base_command, "--output-root", str(technical_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            *base_command,
            "--output-root",
            str(executive_root),
            "--template",
            "executive",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    technical_html = next(technical_root.glob("reports/id-*/*.html")).read_text(encoding="utf-8")
    executive_html = next(executive_root.glob("reports/id-*/*.html")).read_text(encoding="utf-8")
    assert '<details class="technical-details">' in technical_html
    assert executive_html.count('<section class="page') == 6
    assert "Ficha técnica" in executive_html


def test_cli_supplies_external_metadata_only_to_the_executive_template(
    tmp_path: Path,
) -> None:
    workbook = _build_completed_audit(tmp_path / "completed-audit.xlsx")
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        '{"cliente": "Cliente <sintético>", "motivo": "Control & revisión", '
        '"periodo": 2042, "tienda": "   "}',
        encoding="utf-8",
    )
    executive_root = tmp_path / "executive"
    technical_root = tmp_path / "technical"
    base_command = [sys.executable, "scripts/run_completed_audit_report.py", str(workbook)]

    subprocess.run(
        [
            *base_command,
            "--template",
            "executive",
            "--metadata",
            str(metadata_path),
            "--output-root",
            str(executive_root),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            *base_command,
            "--metadata",
            str(metadata_path),
            "--output-root",
            str(technical_root),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    executive_html = next(executive_root.glob("reports/id-*/*.html")).read_text(encoding="utf-8")
    technical_html = next(technical_root.glob("reports/id-*/*.html")).read_text(encoding="utf-8")
    assert "Cliente &lt;sintético&gt;" in executive_html
    assert "Cliente <sintético>" not in executive_html
    assert "Control &amp; revisión" in executive_html
    assert "2042" in executive_html
    assert "<span>Tienda</span><strong>Información pendiente</strong>" in executive_html
    assert "Control & revisión" not in executive_html
    assert "Control &amp; revisión" not in technical_html
    assert "Cliente &lt;sintético&gt;" not in technical_html


@pytest.mark.parametrize(
    ("contents", "expected_error"),
    (
        ("{malformed", "JSON válido"),
        ('["not", "an", "object"]', "objeto JSON"),
        ('"scalar"', "objeto JSON"),
    ),
)
def test_cli_rejects_invalid_metadata_json_cleanly(
    tmp_path: Path,
    contents: str,
    expected_error: str,
) -> None:
    workbook = _build_completed_audit(tmp_path / "completed-audit.xlsx")
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(contents, encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "scripts/run_completed_audit_report.py",
            str(workbook),
            "--template",
            "executive",
            "--metadata",
            str(metadata_path),
            "--output-root",
            str(tmp_path / "reports"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 3
    assert expected_error in result.stdout
    assert "execution_id=" in result.stdout
    assert "outcome=captured_failure" in result.stdout
    assert (tmp_path / "reports" / "executions").is_dir()


def test_cli_rejects_a_missing_metadata_file_cleanly(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "completed-audit.xlsx")

    result = subprocess.run(
        [
            sys.executable,
            "scripts/run_completed_audit_report.py",
            str(workbook),
            "--template",
            "executive",
            "--metadata",
            str(tmp_path / "missing.json"),
            "--output-root",
            str(tmp_path / "reports"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 3
    assert "metadata suministrada no está disponible" in result.stdout
    assert "execution_id=" in result.stdout
    assert "outcome=captured_failure" in result.stdout
    assert (tmp_path / "reports" / "executions").is_dir()


def test_page_two_deterministic_executive_summary_synthesis(tmp_path: Path) -> None:
    report = _report(tmp_path)
    current = report.current_audit
    p1, p2 = _generate_executive_summary_paragraphs(current)

    assert "El resultado no supera el umbral demostrativo" in p1
    assert "precisión consolidada de eventos es 66,67% (2 de 3)" in p1
    assert "Se procesaron 3 filas auditadas distribuidas en 2 secciones." in p1
    assert "cobertura Identity consolidada es de 66,67%" in p1
    assert "precisión de género de 66,67%" in p1
    assert "edad de 66,67%" in p1

    assert "Las principales brechas de precisión de eventos se concentran en" in p2
    assert "El plan de acción prioriza" in p2


def test_page_two_curated_action_plan_prioritizes_and_caps(tmp_path: Path) -> None:
    report = _report(tmp_path)
    curated = _curate_action_plan(report.current_audit)

    assert len(curated) <= 4
    assert any(item["unit"] == "SECTION_01" for item in curated)
    assert any("SENSITIVE OBSERVATION ALPHA" in item["action"] for item in curated)


def test_page_two_visual_parity_and_chromatic_classes(tmp_path: Path) -> None:
    html = render_executive_report_html(_report(tmp_path))

    # Structural components
    assert '<h1 class="page-title">Resumen ejecutivo</h1>' in html
    assert '<div class="summary-callout">' in html
    assert '<h3 class="summary-callout-title">Resumen ejecutivo</h3>' in html
    assert '<div class="section-heading">' in html
    assert '<h3 class="section-title">KPIs principales y metodología</h3>' in html

    # Event Hero Banner with compliance classes
    assert '<div class="event-banner event-banner--noncompliant">' in html
    assert "El resultado no alcanza el umbral demostrativo" in html

    # Dynamic chromatic classes on attribute cards
    assert "method-card--compliant" in html or "method-card--noncompliant" in html
    assert "Cobertura Identity" in html
    assert "Precisión de género" in html
    assert "Precisión de edad" in html

    # Curated action box and traffic legend
    assert '<div class="action-box">' in html
    assert "Plan de acción" in html
    assert '<div class="traffic-legend-pills">' in html
    assert "legend-pill pill--green" in html
    assert "legend-pill pill--yellow" in html
    assert "legend-pill pill--red" in html


def test_page_two_custom_executive_summary_overrides_fallback(tmp_path: Path) -> None:
    report = _report(tmp_path)
    custom_text = (
        "El auditor responsable certifica que la tienda opera según los lineamientos previstos."
    )
    html = render_executive_report_html(
        report,
        metadata={"resumen ejecutivo": custom_text},
    )

    assert custom_text in html
    assert "El resultado no supera el umbral demostrativo" not in html


def test_page_two_attribute_cards_actionable_diagnostics(tmp_path: Path) -> None:
    report = _report(tmp_path)
    html = render_executive_report_html(report)

    # Actionable diagnostic labels
    assert "EVENTOS" in html
    assert "DÉFICIT" in html
    assert "CAUSA" in html

    # Redundant subtitle removed from method cards
    assert "method-count" not in html
    assert "sin Identity" in html
    assert "con discrepancia" in html
    assert "fuera de rango" in html


def test_page_five_presents_empty_state_when_no_evidence_supplied(tmp_path: Path) -> None:
    report = _report(tmp_path)
    html = render_executive_report_html(report)

    assert "Evidencia visual" in html
    assert "0 evidencia(s)" in html
    assert "Sin evidencia visual registrada" in html
    assert "No se adjuntaron capturas de cámaras o zonas" in html
    assert html.count('<section class="page') == 6


def test_page_five_presents_evidence_cards_when_visual_evidence_supplied(
    tmp_path: Path,
) -> None:
    import json

    report = _report(tmp_path)
    dummy_img = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
        "AAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    evidence_payload = [
        {
            "image_data_uri": dummy_img,
            "title": "DEMO-SENSOR-A-ZONE-01",
            "timestamp": "2026-08-18 16:00:38",
            "description": "Caja AA: pérdida recurrente de track al superar zona delimitada.",
        },
        {
            "image_data_uri": dummy_img,
            "title": "DEMO-SENSOR-B-ZONE-02",
            "timestamp": "2026-08-18 16:00:28",
            "description": "Pasillo 28B: baja iluminación afecta identificación de género.",
        },
    ]
    html = render_executive_report_html(
        report,
        metadata={"evidencia visual": json.dumps(evidence_payload)},
    )

    assert "Evidencia visual" in html
    assert "2 evidencia(s)" in html
    assert "Sin evidencia visual registrada" not in html
    assert "DEMO-SENSOR-A-ZONE-01" in html
    assert "2026-08-18 16:00:38" in html
    assert "Caja AA: pérdida recurrente de track" in html
    assert "DEMO-SENSOR-B-ZONE-02" in html
    assert "evidence-grid--2col" in html
    assert html.count('<section class="page') == 6
