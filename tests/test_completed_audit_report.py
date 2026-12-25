import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from audit_system.completed_audit_html import render_completed_audit_html
from audit_system.completed_audit_report import (
    AuditOutcomeMetrics,
    CompletedAuditWorkbookStructureError,
    ObservationDistributionItem,
    WarningCount,
    extract_completed_audit,
)

BASE_HEADERS = (
    "event_time",
    "event_type",
    "eventinfo_type",
    "mac_sensor",
    "zone_name",
    "track_id",
    "identity",
    "gender",
    "age",
)
AUDIT_HEADERS = (
    "track_id",
    "identity",
    "gender",
    "age",
    "mac_sensor",
    "zone_name",
    "event_type",
    "eventinfo_type",
    "event_time",
    "Event_audit",
    "Gender_audit",
    "Age_audit",
    "observation",
)

CANONICAL_AUDIT_HEADERS = (
    "track_id",
    "identity",
    "gender",
    "age",
    "mac_sensor",
    "zone_name",
    "eventinfo_type",
    "event_type",
    "event_time",
    "audit_event",
    "audit_gender",
    "age_audit",
    "observations",
)


def _build_completed_audit(path: Path) -> Path:
    workbook = Workbook()
    general = workbook.active
    general.title = "PRIVATE GENERAL NAME"
    general.append(BASE_HEADERS)
    general.append(
        (
            datetime(2042, 1, 1, 10),
            "Flow",
            "Enter",
            "SENSITIVE-SENSOR",
            "SENSITIVE-ZONE-A",
            "SENSITIVE-TRACK-1",
            "SENSITIVE-IDENTITY-1",
            "Female",
            30,
        )
    )

    section = workbook.create_sheet("SECTION_01")
    section.append(AUDIT_HEADERS)
    section.append(
        (
            "SENSITIVE-TRACK-1",
            "SENSITIVE-IDENTITY-1",
            "Female",
            30,
            "SENSITIVE-SENSOR",
            "SENSITIVE-ZONE-A",
            "Flow",
            "Enter",
            datetime(2042, 1, 1, 10),
            "Bien",
            "Bien",
            "Mal",
            "SENSITIVE OBSERVATION ALPHA",
        )
    )
    section.append(
        (
            "SENSITIVE-TRACK-2",
            "unknown",
            "unknown",
            0,
            "SENSITIVE-SENSOR",
            "SENSITIVE-ZONE-A",
            "Flow",
            "Exit",
            datetime(2042, 1, 1, 10, 5),
            "Mal",
            "Mal",
            "Bien",
            None,
        )
    )
    section.append(())
    section.append(
        (
            "Zona",
            "Eventos",
            "Precisión de Eventos",
            "% Precisión de Eventos",
            "Precision de Genero",
            "% Precisión de Genero",
            "Precisón de Edad",
            "% Precisión de Edad",
            "Identity unknown",
            "% Identity unknown",
            "Genero unknown",
            "% Genero unknown",
            "Edad 0",
            "%Edad 0",
        )
    )
    section.append(
        (
            "SENSITIVE-ZONE-A",
            2,
            2,
            0.5,
            1,
            0.5,
            1,
            0.5,
            1,
            0.5,
            1,
            0.5,
            1,
            "=M6/B6",
        )
    )
    section.append(("SENSITIVE TRAILING NOTE",))

    without_summary = workbook.create_sheet("SECTION_02")
    without_summary.append(AUDIT_HEADERS)
    without_summary.append(
        (
            "SENSITIVE-TRACK-3",
            "SENSITIVE-IDENTITY-3",
            "Male",
            40,
            "SENSITIVE-SENSOR-2",
            "SENSITIVE-ZONE-B",
            "Flow",
            "Enter",
            datetime(2042, 1, 1, 11),
            "Bien",
            "Bien",
            "Bien",
            "SENSITIVE OBSERVATION BETA",
        )
    )
    workbook.save(path)
    return path


def _build_canonical_completed_audit(path: Path) -> Path:
    workbook = Workbook()
    source = workbook.active
    source.title = "SYNTHETIC SOURCE"
    source.append((*BASE_HEADERS, "synthetic_extra"))
    source.append(
        (
            datetime(2042, 1, 1, 10),
            "Flow",
            "Enter",
            "SYNTHETIC-SENSOR",
            "SYNTHETIC-ZONE",
            "SYNTHETIC-TRACK",
            "SYNTHETIC-IDENTITY",
            "Synthetic",
            30,
            "ignored",
        )
    )

    section = workbook.create_sheet("SYNTHETIC CAMERA")
    section.append(CANONICAL_AUDIT_HEADERS)
    section.append(
        (
            "SYNTHETIC-TRACK",
            "SYNTHETIC-IDENTITY",
            "Synthetic",
            30,
            "SYNTHETIC-SENSOR",
            "SYNTHETIC-ZONE",
            "Flow",
            "Enter",
            datetime(2042, 1, 1, 10),
            "Bien",
            "Mal",
            "Bien",
            "SYNTHETIC OBSERVATION",
        )
    )

    master = workbook.create_sheet("TABLA MAESTRA")
    master.append(("synthetic_summary", "synthetic_value"))
    master.append(("ignored", 1))
    workbook.save(path)
    return path


def _build_dual_observation_audit(path: Path) -> Path:
    workbook = Workbook()
    source = workbook.active
    source.title = "SYNTHETIC SOURCE"
    source.append(BASE_HEADERS)

    section = workbook.create_sheet("SYNTHETIC CAMERA")
    section.append((*CANONICAL_AUDIT_HEADERS[:-1], "Observaciones Sensor", "ObservacionesGPU"))
    section.append(
        (
            "SYNTHETIC-TRACK-1",
            "SYNTHETIC-IDENTITY-1",
            "Synthetic",
            30,
            "SYNTHETIC-SENSOR",
            "SYNTHETIC-ZONE",
            "Flow",
            "Enter",
            datetime(2042, 1, 1, 10),
            "Bien",
            "Bien",
            "Bien",
            "SYNTHETIC SENSOR NOTE",
            "SYNTHETIC GPU NOTE",
        )
    )
    section.append(
        (
            "SYNTHETIC-TRACK-2",
            "SYNTHETIC-IDENTITY-2",
            "Synthetic",
            31,
            "SYNTHETIC-SENSOR",
            "SYNTHETIC-ZONE",
            "Flow",
            "Exit",
            datetime(2042, 1, 1, 10, 5),
            "Mal",
            "Mal",
            "Mal",
            None,
            None,
        )
    )
    workbook.save(path)
    return path


def _build_modern_pdh_shaped_audit(path: Path) -> Path:
    workbook = Workbook()
    source = workbook.active
    source.title = "All_Events 99"
    source.append(BASE_HEADERS)
    second_source = workbook.create_sheet("All_Events 1009")
    second_source.append(BASE_HEADERS)
    master = workbook.create_sheet("SYNTHETIC MASTER")
    master.append(("synthetic_summary", "synthetic_value"))

    observation_header_pairs = (
        ("Observaciones Sensor", "ObservacionesGPU"),
        ("Observaciones Sensor", "Observaciones Gpu"),
        ("sensor", "GPU"),
    )
    for section_index in range(1, 12):
        title = f"SYNTHETIC CAMERA {section_index:02d}"
        if section_index == 1:
            title = f"  {title}  "
        section = workbook.create_sheet(title)
        observation_headers = observation_header_pairs[(section_index - 1) % 3]
        section.append((*CANONICAL_AUDIT_HEADERS[:-1], *observation_headers))
        section_rows = 112 if section_index <= 9 else 111
        for row_index in range(section_rows):
            section.append(
                (
                    f"SYNTHETIC-TRACK-{section_index:02d}-{row_index:04d}",
                    f"SYNTHETIC-IDENTITY-{row_index:04d}",
                    "Synthetic",
                    30,
                    f"SYNTHETIC-SENSOR-{section_index:02d}",
                    f"SYNTHETIC-ZONE-{section_index:02d}",
                    "Flow",
                    "Enter",
                    datetime(2042, 1, 1, 10),
                    "Bien",
                    "Bien",
                    "Bien",
                    None,
                    None,
                )
            )
    workbook.save(path)
    return path


def test_canonical_apps_script_workbook_with_source_extras_is_extracted(
    tmp_path: Path,
) -> None:
    report = extract_completed_audit(
        _build_canonical_completed_audit(tmp_path / "canonical.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.current_audit.reviewed_rows == 1
    assert len(report.current_audit.section_metrics) == 1
    assert report.current_audit.global_metrics.event.bien == 1
    assert report.current_audit.global_metrics.gender.mal == 1
    assert report.current_audit.global_metrics.age.bien == 1


def test_dual_observation_profile_unifies_sensor_and_gpu_notes(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_dual_observation_audit(tmp_path / "dual-observations.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    section = report.current_audit.section_metrics[0]
    assert section.rows_with_observation == 1
    assert section.rows_without_observation == 1
    assert section.distinct_observations == 2
    assert section.observation_frequencies == (1, 1)
    assert report.current_audit.observations.rows_with_observation == 1
    assert report.current_audit.observations.rows_without_observation == 1
    assert report.current_audit.observations.distinct_observations == 2


def test_dual_observation_profile_accepts_short_headers_and_spaced_sheet_name(
    tmp_path: Path,
) -> None:
    workbook_path = _build_dual_observation_audit(tmp_path / "short-observations.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook["SYNTHETIC CAMERA"]
    section.title = "  SYNTHETIC CAMERA  "
    section["M1"] = "sensor"
    section["N1"] = "GPU"
    workbook.save(workbook_path)

    report = extract_completed_audit(
        workbook_path,
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    section_metrics = report.current_audit.section_metrics[0]
    assert section_metrics.rows_with_observation == 1
    assert section_metrics.distinct_observations == 2


def test_incomplete_audit_profile_is_rejected_with_a_safe_diagnostic(
    tmp_path: Path,
) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "incomplete.xlsx")
    workbook = load_workbook(workbook_path)
    workbook["SYNTHETIC CAMERA"]["M1"] = None
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "AUDIT_HEADERS_INCOMPLETE"
    assert "SYNTHETIC CAMERA" not in str(caught.value)
    assert str(workbook_path) not in str(caught.value)


def test_duplicate_textual_header_is_rejected(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "duplicate.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook["SYNTHETIC CAMERA"]
    section.cell(1, section.max_column + 1, "track_id")
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "DUPLICATE_HEADER"
    assert "SYNTHETIC CAMERA" not in str(caught.value)


def test_canonical_and_legacy_equivalent_headers_are_rejected(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "semantic-duplicate.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook["SYNTHETIC CAMERA"]
    section.cell(1, section.max_column + 1, "Event_audit")
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "DUPLICATE_SEMANTIC_HEADER"


def test_source_headers_that_collide_after_upstream_normalization_are_rejected(
    tmp_path: Path,
) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "source-collision.xlsx")
    workbook = load_workbook(workbook_path)
    source = workbook["SYNTHETIC SOURCE"]
    source.cell(1, source.max_column + 1, " TRACK_ID ")
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "DUPLICATE_SEMANTIC_HEADER"


def test_source_matching_uses_only_trim_and_lowercase(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "normalized-source.xlsx")
    workbook = load_workbook(workbook_path)
    source = workbook["SYNTHETIC SOURCE"]
    for cell in source[1][: len(BASE_HEADERS)]:
        cell.value = f"  {str(cell.value).upper()}  "
    workbook.save(workbook_path)

    report = extract_completed_audit(workbook_path)

    assert report.current_audit.reviewed_rows == 1


def test_source_matching_does_not_normalize_underscores(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "source-underscore.xlsx")
    workbook = load_workbook(workbook_path)
    source = workbook["SYNTHETIC SOURCE"]
    source["F1"] = "track-id"
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert caught.value.code == "SOURCE_SHEET_NOT_FOUND"


def test_audit_profile_matching_does_not_normalize_case(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "audit-case.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook["SYNTHETIC CAMERA"]
    section["J1"] = "AUDIT_EVENT"
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert caught.value.code == "AUDIT_HEADERS_INCOMPLETE"


def test_canonical_minimal_workbook_is_accepted(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "minimal.xlsx")
    workbook = load_workbook(workbook_path)
    source = workbook["SYNTHETIC SOURCE"]
    source.delete_cols(len(BASE_HEADERS) + 1)
    del workbook["TABLA MAESTRA"]
    workbook.save(workbook_path)

    report = extract_completed_audit(workbook_path)

    assert report.current_audit.reviewed_rows == 1


def test_audit_section_with_extra_header_is_rejected(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "audit-extra.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook["SYNTHETIC CAMERA"]
    section.cell(1, section.max_column + 1, "synthetic_extra")
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "AUDIT_HEADERS_INCOMPLETE"


def test_canonical_and_legacy_profiles_across_sections_are_rejected(
    tmp_path: Path,
) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "mixed-profiles.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook.create_sheet("SYNTHETIC LEGACY CAMERA")
    section.append(AUDIT_HEADERS)
    section.append(
        (
            datetime(2042, 1, 1, 11),
            "Flow",
            "Enter",
            "SYNTHETIC-SENSOR-2",
            "SYNTHETIC-ZONE-2",
            "SYNTHETIC-TRACK-2",
            "SYNTHETIC-IDENTITY-2",
            "Synthetic",
            40,
            "Bien",
            "Bien",
            "Mal",
            "SYNTHETIC LEGACY OBSERVATION",
        )
    )
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "MIXED_HEADER_PROFILES"


def test_observacion_good_bad_legacy_profile_is_rejected(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "unsupported-legacy.xlsx")
    workbook = load_workbook(workbook_path)
    section = workbook["SYNTHETIC CAMERA"]
    for column, header in enumerate(
        ("Event_audit", "Gender_audit", "Age_audit", "Observación"), start=10
    ):
        section.cell(1, column, header)
    for column, value in enumerate(("Good", "Bad", "Good", "SYNTHETIC"), start=10):
        section.cell(2, column, value)
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "UNSUPPORTED_LEGACY_PROFILE"


def test_multiple_source_sheets_are_accepted(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "multiple-source.xlsx")
    workbook = load_workbook(workbook_path)
    workbook["SYNTHETIC SOURCE"].title = "All_Events 99"
    source = workbook.create_sheet("All_Events 1009")
    source.append(BASE_HEADERS)
    workbook.save(workbook_path)

    report = extract_completed_audit(
        workbook_path,
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.current_audit.section_count == 1
    assert report.current_audit.reviewed_rows == 1


def test_modern_pdh_shaped_audit_extracts_eleven_sections_and_1230_rows(
    tmp_path: Path,
) -> None:
    report = extract_completed_audit(
        _build_modern_pdh_shaped_audit(tmp_path / "modern-pdh-shaped.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.current_audit.section_count == 11
    assert report.current_audit.reviewed_rows == 1230


def test_workbook_without_audit_sections_is_rejected(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "no-audit.xlsx")
    workbook = load_workbook(workbook_path)
    del workbook["SYNTHETIC CAMERA"]
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "AUDIT_SECTIONS_NOT_FOUND"


def test_workbook_without_source_sheet_is_rejected(tmp_path: Path) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "no-source.xlsx")
    workbook = load_workbook(workbook_path)
    del workbook["SYNTHETIC SOURCE"]
    workbook.save(workbook_path)

    with pytest.raises(CompletedAuditWorkbookStructureError) as caught:
        extract_completed_audit(workbook_path)

    assert getattr(caught.value, "code", None) == "SOURCE_SHEET_NOT_FOUND"


def test_completed_audit_uses_trimmed_worksheet_titles_as_section_ids(
    tmp_path: Path,
) -> None:
    workbook_path = _build_completed_audit(tmp_path / "named-sections.xlsx")
    workbook = load_workbook(workbook_path)
    workbook["SECTION_01"].title = " Camara SAT-N0-2 "
    workbook["SECTION_02"].title = "Acceso Principal"
    workbook.save(workbook_path)

    report = extract_completed_audit(
        workbook_path,
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert tuple(section.section_id for section in report.current_audit.section_metrics) == (
        "Camara SAT-N0-2",
        "Acceso Principal",
    )


def test_completed_audit_is_extracted_through_report_seam(
    tmp_path: Path,
) -> None:
    workbook_path = _build_completed_audit(tmp_path / "completed-audit.xlsx")

    report = extract_completed_audit(
        workbook_path,
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.current_audit.reviewed_rows == 3
    assert len(report.current_audit.section_metrics) == 2
    section = report.current_audit.section_metrics[0]
    assert section.section_id == "SECTION_01"
    assert section.reviewed_rows == 2
    assert section.event.bien == 1
    assert section.event.mal == 1
    assert section.event.bien_percentage == 50.0
    assert section.gender.bien_percentage == 50.0
    assert section.age.bien_percentage == 50.0
    assert section.identity_unknown_or_blank == 1
    assert section.gender_unknown_or_blank == 1
    assert section.age_zero_or_blank == 1
    assert section.rows_with_observation == 1
    assert section.rows_without_observation == 1
    assert section.distinct_observations == 1


def test_report_data_aggregates_rows_and_compares_stored_summaries_without_leaks(
    tmp_path: Path,
) -> None:
    workbook_path = _build_completed_audit(tmp_path / "completed-audit.xlsx")

    report = extract_completed_audit(
        workbook_path,
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    global_metrics = report.current_audit.global_metrics
    assert global_metrics.event == pytest.approx(
        AuditOutcomeMetrics(bien=2, mal=1, bien_percentage=66.67)
    )
    assert global_metrics.gender.bien == 2
    assert global_metrics.age.mal == 1
    assert report.current_audit.availability.identity_unknown_or_blank == 1
    assert report.current_audit.observations.rows_with_observation == 2
    assert report.current_audit.observations.rows_without_observation == 1
    assert report.current_audit.observations.distinct_observations == 2
    assert report.current_audit.observations.distribution == (
        ObservationDistributionItem("OBSERVATION_01", 1),
        ObservationDistributionItem("OBSERVATION_02", 1),
    )
    assert report.current_audit.section_metrics[0].summary_status == "PRESENTE"
    assert report.current_audit.section_metrics[1].summary_status == "AUSENTE"
    assert len(report.stored_metric_comparison) == 13
    assert {item.zone_id for item in report.stored_metric_comparison} == {"ZONE_01"}
    assert any(
        item.metric == "event.bien_percentage"
        and item.section_id == "SECTION_01"
        and item.zone_id == "ZONE_01"
        and item.stored_value == 50.0
        and item.reproduced_value == 50.0
        for item in report.stored_metric_comparison
    )
    assert any(warning.code == "SUMMARY_ABSENT" for warning in report.warnings)
    assert any(warning.code == "MANUAL_SUMMARY_VALUE" for warning in report.warnings)
    assert any(warning.code == "STORED_METRIC_DIFFERENCE" for warning in report.warnings)
    assert any(warning.code == "STORED_VALUE_UNAVAILABLE" for warning in report.warnings)
    assert report.pending_metadata == (
        "cliente",
        "tienda",
        "producto",
        "fecha de auditoría",
        "periodo",
        "motivo",
        "elaborado por",
        "revisado por",
    )
    serialized = repr(report)
    assert "SECTION_01" in serialized
    assert "SECTION_02" in serialized
    assert "SENSITIVE OBSERVATION ALPHA" in serialized
    assert "SENSITIVE OBSERVATION BETA" in serialized
    assert "SENSITIVE-ZONE-A" in serialized
    assert "SENSITIVE-SENSOR" in serialized
    for sensitive in ("SENSITIVE-TRACK", "SENSITIVE-IDENTITY"):
        assert sensitive not in serialized


def test_report_data_calculates_identity_availability(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.current_audit.identity_available == 2
    assert report.current_audit.identity_percentage == pytest.approx(66.67)


def test_section_metrics_include_identity_availability_and_distinct_observation_notes(
    tmp_path: Path,
) -> None:
    report = extract_completed_audit(
        _build_dual_observation_audit(tmp_path / "section-derived-metrics.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    section = report.current_audit.section_metrics[0]
    assert section.identity_available == 2
    assert section.identity_percentage == pytest.approx(100.0)
    assert section.observation_notes == (
        "SYNTHETIC GPU NOTE",
        "SYNTHETIC SENSOR NOTE",
    )
    assert section.sensor_mac == "SYNTHETIC-SENSOR"
    assert section.zone_name == "SYNTHETIC-ZONE"


def test_report_data_calculates_section_count(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.current_audit.section_count == 2


def test_report_data_aggregates_stored_metric_comparisons_by_section(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    with_summary, without_summary = report.current_audit.section_metrics
    assert with_summary.stored_metric_comparisons == 13
    assert with_summary.stored_metric_differences == 1
    assert with_summary.stored_metric_unavailable == 1
    assert without_summary.stored_metric_comparisons == 0
    assert without_summary.stored_metric_differences == 0
    assert without_summary.stored_metric_unavailable == 0


def test_report_data_groups_warnings_by_code_deterministically(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    assert report.warning_counts == (
        WarningCount("MANUAL_SUMMARY_VALUE", 1),
        WarningCount("STORED_METRIC_DIFFERENCE", 1),
        WarningCount("STORED_VALUE_UNAVAILABLE", 1),
        WarningCount("SUMMARY_ABSENT", 1),
    )


def test_html_is_a_visual_anonymized_single_audit_report(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    html = render_completed_audit_html(report)

    assert report.source.filename not in html
    assert "Informe DEMO — Auditoría individual" in html
    assert (
        "Prototipo. Resultados extraídos automáticamente de una auditoría terminada. "
        "No representa un informe certificado."
    ) in html
    assert "Agregado físico de las filas auditadas detectadas." in html
    assert "2 secciones" in html
    assert "3 filas auditadas" in html
    assert "Detección de eventos" in html
    assert "Género" in html
    assert "Edad" in html
    assert "66,67%" in html
    assert "Correcto: <strong>2</strong>" in html
    assert "Con diferencia: <strong>1</strong>" in html
    assert "Identidad no disponible" in html
    assert "Género no disponible" in html
    assert "Edad en cero o no disponible" in html
    assert "Identity unknown/vacía" not in html
    assert "<h3>Event</h3>" not in html
    assert "<h3>Gender</h3>" not in html
    assert "<h3>Age</h3>" not in html
    assert "SECTION_01" in html
    assert "SECTION_02" in html
    assert "Resumen no presente; cálculo reproducido desde filas." in html
    assert "Metadata pendiente" in html
    assert "cliente" in html
    assert "Cumple" not in html
    assert "Muy Bueno" not in html
    for sensitive in (
        "SENSITIVE-ZONE-A",
        "SENSITIVE-SENSOR",
        "SENSITIVE-TRACK",
        "SENSITIVE-IDENTITY",
        "SENSITIVE OBSERVATION",
    ):
        assert sensitive not in html


def test_html_aggregates_warnings_and_keeps_full_detail_in_a_technical_section(
    tmp_path: Path,
) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    html = render_completed_audit_html(report)

    assert "Resumen de advertencias" in html
    assert "Diferencias en métricas almacenadas" in html
    assert "Variantes de fórmula" in html
    assert "Valores almacenados no disponibles" in html
    assert "Valores manuales en resúmenes" in html
    assert "Resúmenes ausentes" in html
    assert '<details class="technical-details">' in html
    assert "Detalles técnicos y procedencia" in html
    assert "STORED_METRIC_DIFFERENCE" in html
    assert "SUMMARY_ABSENT" in html
    assert report.source.sha256 in html
    assert report.provenance[0] in html


def test_technical_html_presents_only_controlled_operator_request_context(
    tmp_path: Path,
) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "PRIVATE-source.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )
    html = render_completed_audit_html(
        report,
        {
            "tienda": "Tienda Sintética",
            "fecha de asignacion": "2026-08-29",
            "auditor responsable": "QA Uno",
            "elaborado por": "QA Dos",
            "producto": "People counting demo",
            "reporting readiness declared": "true",
            "motivo": "Revisión sintética",
            "referencia de tarea": "PRIVATE-TASK-REFERENCE",
            "private extra": "PRIVATE-METADATA",
        },
    )

    assert "Tienda Sintética" in html
    assert "QA Uno" in html
    assert "QA Dos" in html
    assert "Revisado por" in html
    assert "Pendiente" in html
    assert "Revisión sintética" in html
    assert "PRIVATE-TASK-REFERENCE" not in html
    assert "PRIVATE-METADATA" not in html


def test_html_shows_only_aggregate_observation_counts(tmp_path: Path) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    html = render_completed_audit_html(report)

    assert "Con observación" in html
    assert "Sin observación" in html
    assert "Observaciones distintas" in html
    assert "OBSERVATION_01" not in html
    assert "OBSERVATION_02" not in html


def test_html_keeps_traceability_out_of_the_executive_view_and_clarifies_the_table(
    tmp_path: Path,
) -> None:
    report = extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=datetime(2042, 1, 2, tzinfo=UTC),
    )

    html = render_completed_audit_html(report)

    technical_details_start = html.index('<details class="technical-details">')
    assert html.count(report.source.sha256) == 1
    assert html.index(report.source.sha256) > technical_details_start
    assert "Detección de eventos<br><span>Correcto</span>" in html
    assert "Género<br><span>Correcto</span>" in html
    assert "Edad<br><span>Correcto</span>" in html
    assert "Diferencias de métricas" in html
    assert '<div class="table-scroll">' in html


def test_command_generates_unique_registered_html_with_a_safe_summary(tmp_path: Path) -> None:
    workbook_path = _build_completed_audit(tmp_path / "completed-audit.xlsx")
    output_root = tmp_path / "reports"
    command = [
        sys.executable,
        "scripts/run_completed_audit_report.py",
        str(workbook_path),
        "--output-root",
        str(output_root),
    ]

    first = subprocess.run(command, check=True, capture_output=True, text=True)
    subprocess.run(command, check=True, capture_output=True, text=True)

    reports = sorted(output_root.glob("reports/id-*/*.html"))
    assert len(reports) == 2
    assert reports[0] != reports[1]
    assert "execution_id=" in first.stdout
    assert "outcome=success" in first.stdout
    assert "requested_variant=technical" in first.stdout
    assert "artifact_history=registered" in first.stdout
    assert "artifact_status=available" in first.stdout
    assert "artifact_reference=reports/" in first.stdout
    assert "{" not in first.stdout
    for sensitive in (
        "PRIVATE SECTION NAME",
        "SENSITIVE-ZONE-A",
        "SENSITIVE-SENSOR",
        "SENSITIVE-TRACK",
        "SENSITIVE-IDENTITY",
        "SENSITIVE OBSERVATION",
    ):
        assert sensitive not in first.stdout
