"""Read-only, provisional extraction for one observed completed-audit pattern."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from openpyxl import load_workbook

BASE_HEADERS = frozenset(
    {
        "event_time",
        "event_type",
        "eventinfo_type",
        "mac_sensor",
        "zone_name",
        "track_id",
        "identity",
        "gender",
        "age",
    }
)
LEGACY_AUDIT_FIELD_HEADERS = frozenset(
    {
        "Event_audit",
        "Gender_audit",
        "Age_audit",
        "observation",
    }
)
AUDIT_HEADERS = BASE_HEADERS | LEGACY_AUDIT_FIELD_HEADERS
CANONICAL_AUDIT_FIELD_HEADERS = frozenset(
    {
        "audit_event",
        "audit_gender",
        "age_audit",
        "observations",
    }
)
CANONICAL_AUDIT_HEADERS = BASE_HEADERS | CANONICAL_AUDIT_FIELD_HEADERS
_CANONICAL_OUTCOME_HEADERS = frozenset({"audit_event", "audit_gender", "age_audit"})
_DUAL_OBSERVATION_HEADER_PAIRS = (
    ("Observaciones Sensor", "ObservacionesGPU"),
    ("Observaciones Sensor", "Observaciones Gpu"),
    ("sensor", "GPU"),
)
_DUAL_OBSERVATION_AUDIT_FIELD_HEADERS = _CANONICAL_OUTCOME_HEADERS | frozenset(
    header for pair in _DUAL_OBSERVATION_HEADER_PAIRS for header in pair
)
_DUAL_OBSERVATION_PROFILES = {
    BASE_HEADERS | _CANONICAL_OUTCOME_HEADERS | frozenset(pair): pair
    for pair in _DUAL_OBSERVATION_HEADER_PAIRS
}
UNSUPPORTED_LEGACY_AUDIT_FIELD_HEADERS = frozenset(
    {
        "Event_audit",
        "Gender_audit",
        "Age_audit",
        "Observación",
    }
)
UNSUPPORTED_LEGACY_AUDIT_HEADERS = BASE_HEADERS | UNSUPPORTED_LEGACY_AUDIT_FIELD_HEADERS
AUDIT_HEADER_MARKERS = (
    CANONICAL_AUDIT_FIELD_HEADERS
    | _DUAL_OBSERVATION_AUDIT_FIELD_HEADERS
    | LEGACY_AUDIT_FIELD_HEADERS
    | UNSUPPORTED_LEGACY_AUDIT_FIELD_HEADERS
)
_AUDIT_HEADER_SEMANTICS = {
    "audit_event": "event",
    "Event_audit": "event",
    "audit_gender": "gender",
    "Gender_audit": "gender",
    "age_audit": "age",
    "Age_audit": "age",
    "observations": "observations",
    "observation": "observations",
    "Observación": "observations",
    "Observaciones Sensor": "sensor_observations",
    "ObservacionesGPU": "gpu_observations",
    "Observaciones Gpu": "gpu_observations",
    "sensor": "sensor_observations",
    "GPU": "gpu_observations",
}
_PROFILE_COLUMNS = {
    "CANONICAL": {
        "Event_audit": "audit_event",
        "Gender_audit": "audit_gender",
        "Age_audit": "age_audit",
        "observation": "observations",
    },
    "LEGACY": {
        "Event_audit": "Event_audit",
        "Gender_audit": "Gender_audit",
        "Age_audit": "Age_audit",
        "observation": "observation",
    },
    "DUAL_OBSERVATION": {
        "Event_audit": "audit_event",
        "Gender_audit": "audit_gender",
        "Age_audit": "age_audit",
    },
}


class CompletedAuditWorkbookStructureError(ValueError):
    """Safe structural rejection for the completed-audit workbook interface."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


PENDING_METADATA = (
    "cliente",
    "tienda",
    "producto",
    "fecha de auditoría",
    "periodo",
    "motivo",
    "elaborado por",
    "revisado por",
)


@dataclass(frozen=True, slots=True)
class AuditOutcomeMetrics:
    bien: int
    mal: int
    bien_percentage: float


@dataclass(frozen=True, slots=True)
class AggregateOutcomeMetrics:
    event: AuditOutcomeMetrics
    gender: AuditOutcomeMetrics
    age: AuditOutcomeMetrics


@dataclass(frozen=True, slots=True)
class AvailabilityMetrics:
    identity_unknown_or_blank: int
    gender_unknown_or_blank: int
    age_zero_or_blank: int


@dataclass(frozen=True, slots=True)
class ObservationDistributionItem:
    observation_id: str
    rows: int


@dataclass(frozen=True, slots=True)
class ObservationSummary:
    rows_with_observation: int
    rows_without_observation: int
    distinct_observations: int
    distribution: tuple[ObservationDistributionItem, ...]


@dataclass(frozen=True, slots=True)
class SectionMetrics:
    section_id: str
    reviewed_rows: int
    event: AuditOutcomeMetrics
    gender: AuditOutcomeMetrics
    age: AuditOutcomeMetrics
    identity_unknown_or_blank: int
    identity_available: int
    identity_percentage: float
    gender_unknown_or_blank: int
    age_zero_or_blank: int
    rows_with_observation: int
    rows_without_observation: int
    distinct_observations: int
    observation_frequencies: tuple[int, ...]
    observation_notes: tuple[str, ...]
    summary_status: str
    stored_metric_comparisons: int
    stored_metric_differences: int
    stored_metric_unavailable: int
    sensor_mac: str = ""
    zone_name: str = ""


@dataclass(frozen=True, slots=True)
class CurrentAuditMetrics:
    reviewed_rows: int
    section_count: int
    global_metrics: AggregateOutcomeMetrics
    section_metrics: tuple[SectionMetrics, ...]
    availability: AvailabilityMetrics
    identity_available: int
    identity_percentage: float
    observations: ObservationSummary


@dataclass(frozen=True, slots=True)
class ReportSource:
    filename: str
    sha256: str
    extracted_at: datetime


@dataclass(frozen=True, slots=True)
class StoredMetricComparison:
    section_id: str
    zone_id: str
    metric: str
    stored_value: float | None
    reproduced_value: float
    difference: float | None
    stored_source: str


@dataclass(frozen=True, slots=True)
class ReportWarning:
    code: str
    section_id: str | None
    message: str


@dataclass(frozen=True, slots=True)
class WarningCount:
    code: str
    count: int


@dataclass(frozen=True, slots=True)
class CompletedAuditReportData:
    """Provisional report projection, deliberately not a domain contract."""

    source: ReportSource
    current_audit: CurrentAuditMetrics
    stored_metric_comparison: tuple[StoredMetricComparison, ...]
    warnings: tuple[ReportWarning, ...]
    warning_counts: tuple[WarningCount, ...]
    pending_metadata: tuple[str, ...]
    provenance: tuple[str, ...]


@dataclass(slots=True)
class _ExtractedSection:
    metrics: SectionMetrics
    observations: Counter[str]
    comparisons: list[StoredMetricComparison]
    warnings: list[ReportWarning]
    formula_signatures: dict[str, set[str]]


def extract_completed_audit(
    workbook_path: Path, *, extracted_at: datetime | None = None
) -> CompletedAuditReportData:
    """Extract the currently observed completed-audit workbook pattern."""

    workbook = load_workbook(workbook_path, data_only=False, read_only=False)
    cached = load_workbook(workbook_path, data_only=True, read_only=False)
    classified_sections: list[tuple[int, object, dict[str, int], str]] = []
    source_count = 0
    for sheet_index, worksheet in enumerate(workbook.worksheets):
        headers = _header_columns(worksheet)
        names = frozenset(headers)
        dual_observation_pair = _DUAL_OBSERVATION_PROFILES.get(names)
        semantic_fields = [
            _AUDIT_HEADER_SEMANTICS[name] for name in names if name in _AUDIT_HEADER_SEMANTICS
        ]
        if len(semantic_fields) != len(set(semantic_fields)):
            raise CompletedAuditWorkbookStructureError(
                "DUPLICATE_SEMANTIC_HEADER",
                "Una hoja contiene más de una cabecera para el mismo campo auditado.",
            )
        if names == CANONICAL_AUDIT_HEADERS:
            profile = "CANONICAL"
        elif dual_observation_pair is not None:
            profile = "DUAL_OBSERVATION"
        elif names == AUDIT_HEADERS:
            profile = "LEGACY"
        elif names == UNSUPPORTED_LEGACY_AUDIT_HEADERS:
            raise CompletedAuditWorkbookStructureError(
                "UNSUPPORTED_LEGACY_PROFILE",
                "El workbook usa un perfil histórico de columnas que no está soportado.",
            )
        elif names & AUDIT_HEADER_MARKERS:
            raise CompletedAuditWorkbookStructureError(
                "AUDIT_HEADERS_INCOMPLETE",
                "Una sección auditada no contiene un perfil de columnas completo.",
            )
        else:
            source_headers = [str(value).strip().lower() for value in names]
            if BASE_HEADERS.issubset(source_headers):
                if len(source_headers) != len(set(source_headers)):
                    raise CompletedAuditWorkbookStructureError(
                        "DUPLICATE_SEMANTIC_HEADER",
                        "Una hoja source contiene cabeceras equivalentes duplicadas.",
                    )
                source_count += 1
                continue
            continue
        normalized_headers = {
            **headers,
            **{
                internal_name: headers[workbook_name]
                for internal_name, workbook_name in _PROFILE_COLUMNS[profile].items()
            },
        }
        if dual_observation_pair is not None:
            normalized_headers.update(
                observation=headers[dual_observation_pair[0]],
                observation_secondary=headers[dual_observation_pair[1]],
            )
        classified_sections.append((sheet_index, worksheet, normalized_headers, profile))

    if source_count == 0:
        raise CompletedAuditWorkbookStructureError(
            "SOURCE_SHEET_NOT_FOUND",
            "El workbook no contiene una hoja source con las columnas requeridas.",
        )
    if not classified_sections:
        raise CompletedAuditWorkbookStructureError(
            "AUDIT_SECTIONS_NOT_FOUND",
            "El workbook no contiene secciones auditadas válidas.",
        )
    if len({profile for *_rest, profile in classified_sections}) > 1:
        raise CompletedAuditWorkbookStructureError(
            "MIXED_HEADER_PROFILES",
            "El workbook mezcla perfiles de columnas auditadas.",
        )

    sections: list[_ExtractedSection] = []
    for sheet_index, worksheet, headers, _profile in classified_sections:
        audit_rows = [
            row
            for row in range(2, worksheet.max_row + 1)
            if any(
                worksheet.cell(row, headers[name]).value in {"Bien", "Mal"}
                for name in ("Event_audit", "Gender_audit", "Age_audit")
            )
        ]
        section_id = worksheet.title.strip()
        sections.append(
            _extract_section(
                worksheet,
                cached.worksheets[sheet_index],
                headers,
                audit_rows,
                section_id=section_id,
            )
        )

    warnings = [warning for section in sections for warning in section.warnings]
    signatures: dict[str, set[str]] = defaultdict(set)
    for section in sections:
        for metric, values in section.formula_signatures.items():
            signatures[metric].update(values)
    for metric, variants in sorted(signatures.items()):
        if len(variants) > 1:
            warnings.append(
                ReportWarning(
                    code="FORMULA_VARIANT",
                    section_id=None,
                    message=f"Se observaron variantes de fórmula para {metric}.",
                )
            )

    section_metrics = tuple(section.metrics for section in sections)
    reviewed_rows = sum(section.reviewed_rows for section in section_metrics)
    observation_counts: Counter[str] = Counter()
    for section in sections:
        observation_counts.update(section.observations)
    ordered_observations = sorted(observation_counts.items(), key=lambda item: (-item[1], item[0]))
    current = CurrentAuditMetrics(
        reviewed_rows=reviewed_rows,
        section_count=len(section_metrics),
        global_metrics=AggregateOutcomeMetrics(
            event=_aggregate_outcome(section_metrics, "event", reviewed_rows),
            gender=_aggregate_outcome(section_metrics, "gender", reviewed_rows),
            age=_aggregate_outcome(section_metrics, "age", reviewed_rows),
        ),
        section_metrics=section_metrics,
        availability=AvailabilityMetrics(
            identity_unknown_or_blank=sum(
                section.identity_unknown_or_blank for section in section_metrics
            ),
            gender_unknown_or_blank=sum(
                section.gender_unknown_or_blank for section in section_metrics
            ),
            age_zero_or_blank=sum(section.age_zero_or_blank for section in section_metrics),
        ),
        identity_available=reviewed_rows
        - sum(section.identity_unknown_or_blank for section in section_metrics),
        identity_percentage=round(
            100
            * (
                reviewed_rows
                - sum(section.identity_unknown_or_blank for section in section_metrics)
            )
            / reviewed_rows,
            2,
        )
        if reviewed_rows
        else 0.0,
        observations=ObservationSummary(
            rows_with_observation=sum(section.rows_with_observation for section in section_metrics),
            rows_without_observation=sum(
                section.rows_without_observation for section in section_metrics
            ),
            distinct_observations=len(observation_counts),
            distribution=tuple(
                ObservationDistributionItem(f"OBSERVATION_{index:02d}", rows)
                for index, (_text, rows) in enumerate(ordered_observations, start=1)
            ),
        ),
    )
    return CompletedAuditReportData(
        source=ReportSource(
            filename=workbook_path.name,
            sha256=_sha256(workbook_path),
            extracted_at=extracted_at or datetime.now(UTC),
        ),
        current_audit=current,
        stored_metric_comparison=tuple(
            comparison for section in sections for comparison in section.comparisons
        ),
        warnings=tuple(warnings),
        warning_counts=tuple(
            WarningCount(code, count)
            for code, count in sorted(Counter(warning.code for warning in warnings).items())
        ),
        pending_metadata=PENDING_METADATA,
        provenance=(
            "Archivo fuente leído sin modificaciones y referenciado por SHA-256.",
            "Identificadores de sección derivados directamente de las hojas auditadas.",
            "Métricas globales calculadas como agregado físico de filas auditadas detectadas.",
        ),
    )


def _header_columns(worksheet) -> dict[str, int]:
    header_items = [
        (str(cell.value), cell.column) for cell in worksheet[1] if cell.value is not None
    ]
    names = [name for name, _column in header_items]
    if len(names) != len(set(names)):
        raise CompletedAuditWorkbookStructureError(
            "DUPLICATE_HEADER",
            "Una hoja contiene una cabecera textual duplicada.",
        )
    return dict(header_items)


def _extract_section(
    worksheet, cached_worksheet, headers, rows, *, section_id: str
) -> _ExtractedSection:
    event = _outcome(worksheet, headers, rows, "Event_audit")
    gender = _outcome(worksheet, headers, rows, "Gender_audit")
    age = _outcome(worksheet, headers, rows, "Age_audit")
    identities = [worksheet.cell(row, headers["identity"]).value for row in rows]
    genders = [worksheet.cell(row, headers["gender"]).value for row in rows]
    ages = [worksheet.cell(row, headers["age"]).value for row in rows]
    sensor_mac = _first_non_empty_text(
        worksheet.cell(row, headers["mac_sensor"]).value for row in rows
    )
    zone_name = _first_non_empty_text(
        worksheet.cell(row, headers["zone_name"]).value for row in rows
    )
    observation_columns = tuple(
        headers[name] for name in ("observation", "observation_secondary") if name in headers
    )
    observations = [
        tuple(worksheet.cell(row, column).value for column in observation_columns) for row in rows
    ]
    observation_counts = Counter(
        str(value) for row_values in observations for value in row_values if value not in (None, "")
    )
    rows_with_observation = sum(
        any(value not in (None, "") for value in row_values) for row_values in observations
    )
    identity_unknown_or_blank = sum(value in (None, "", "unknown") for value in identities)
    summary_row = _summary_header_row(worksheet, rows)
    warnings: list[ReportWarning] = []
    comparisons: list[StoredMetricComparison] = []
    signatures: dict[str, set[str]] = defaultdict(set)
    if summary_row is None:
        warnings.append(
            ReportWarning(
                code="SUMMARY_ABSENT",
                section_id=section_id,
                message="Resumen no presente; cálculo reproducido desde filas.",
            )
        )
    else:
        comparisons, summary_warnings, signatures = _compare_summary(
            worksheet,
            cached_worksheet,
            headers,
            rows,
            summary_row,
            section_id,
        )
        warnings.extend(summary_warnings)
    return _ExtractedSection(
        metrics=SectionMetrics(
            section_id=section_id,
            reviewed_rows=len(rows),
            event=event,
            gender=gender,
            age=age,
            identity_unknown_or_blank=identity_unknown_or_blank,
            identity_available=len(rows) - identity_unknown_or_blank,
            identity_percentage=round(100 * (len(rows) - identity_unknown_or_blank) / len(rows), 2)
            if rows
            else 0.0,
            gender_unknown_or_blank=sum(value in (None, "", "unknown") for value in genders),
            age_zero_or_blank=sum(value in (None, "", 0) for value in ages),
            rows_with_observation=rows_with_observation,
            rows_without_observation=len(observations) - rows_with_observation,
            distinct_observations=len(observation_counts),
            observation_frequencies=tuple(sorted(observation_counts.values(), reverse=True)),
            observation_notes=tuple(sorted(observation_counts)),
            summary_status="PRESENTE" if summary_row is not None else "AUSENTE",
            stored_metric_comparisons=len(comparisons),
            stored_metric_differences=sum(
                item.difference not in (None, 0.0) for item in comparisons
            ),
            stored_metric_unavailable=sum(item.difference is None for item in comparisons),
            sensor_mac=sensor_mac,
            zone_name=zone_name,
        ),
        observations=observation_counts,
        comparisons=comparisons,
        warnings=warnings,
        formula_signatures=signatures,
    )


def _first_non_empty_text(values) -> str:
    return next(
        (text for value in values if value is not None and (text := str(value).strip())),
        "",
    )


def _outcome(worksheet, headers, rows, name: str) -> AuditOutcomeMetrics:
    values = [worksheet.cell(row, headers[name]).value for row in rows]
    bien = values.count("Bien")
    mal = values.count("Mal")
    return AuditOutcomeMetrics(
        bien=bien,
        mal=mal,
        bien_percentage=round(100 * bien / len(rows), 2) if rows else 0.0,
    )


def _aggregate_outcome(sections, field: str, reviewed_rows: int) -> AuditOutcomeMetrics:
    bien = sum(getattr(section, field).bien for section in sections)
    mal = sum(getattr(section, field).mal for section in sections)
    return AuditOutcomeMetrics(
        bien=bien,
        mal=mal,
        bien_percentage=round(100 * bien / reviewed_rows, 2) if reviewed_rows else 0.0,
    )


def _summary_header_row(worksheet, rows: list[int]) -> int | None:
    after = max(rows, default=1) + 1
    for row in range(after, worksheet.max_row + 1):
        values = {_normalize(cell.value) for cell in worksheet[row] if cell.value is not None}
        if {"zona", "eventos"}.issubset(values):
            return row
    return None


def _compare_summary(worksheet, cached, headers, rows, summary_row: int, section_id: str):
    summary_headers = {
        _normalize(cell.value): cell.column for cell in worksheet[summary_row] if cell.value
    }
    metric_columns = _summary_metric_columns(summary_headers)
    zone_values = []
    zone_column = summary_headers["zona"]
    audited_zones = {
        worksheet.cell(row, headers["zone_name"]).value
        for row in rows
        if worksheet.cell(row, headers["zone_name"]).value not in (None, "")
    }
    for row in range(summary_row + 1, worksheet.max_row + 1):
        zone = worksheet.cell(row, zone_column).value
        if zone not in audited_zones:
            continue
        zone_values.append((row, zone))
    zone_aliases = {zone: f"ZONE_{index:02d}" for index, (_row, zone) in enumerate(zone_values, 1)}
    comparisons: list[StoredMetricComparison] = []
    warnings: list[ReportWarning] = []
    signatures: dict[str, set[str]] = defaultdict(set)
    manual_seen = False
    for summary_data_row, zone in zone_values:
        zone_rows = [row for row in rows if worksheet.cell(row, headers["zone_name"]).value == zone]
        reproduced = _reproduced_zone_values(worksheet, headers, zone_rows)
        for metric, column in metric_columns.items():
            formula_cell = worksheet.cell(summary_data_row, column)
            cached_value = cached.cell(summary_data_row, column).value
            source = "formula" if formula_cell.data_type == "f" else "manual"
            if source == "manual" and not manual_seen:
                warnings.append(
                    ReportWarning(
                        code="MANUAL_SUMMARY_VALUE",
                        section_id=section_id,
                        message="El resumen contiene al menos un valor manual.",
                    )
                )
                manual_seen = True
            if source == "formula":
                formula = formula_cell.value
                formula_text = formula.text if hasattr(formula, "text") else str(formula)
                signatures[metric].add(re.sub(r"\d+", "#", formula_text))
            stored = _numeric_stored_value(cached_value, percentage=metric.endswith("percentage"))
            if stored is None:
                warnings.append(
                    ReportWarning(
                        code="STORED_VALUE_UNAVAILABLE",
                        section_id=section_id,
                        message=f"Valor almacenado no disponible para {metric}.",
                    )
                )
            difference = round(stored - reproduced[metric], 6) if stored is not None else None
            if difference not in (None, 0.0):
                warnings.append(
                    ReportWarning(
                        code="STORED_METRIC_DIFFERENCE",
                        section_id=section_id,
                        message=f"Diferencia técnica detectada para {metric}.",
                    )
                )
            comparisons.append(
                StoredMetricComparison(
                    section_id=section_id,
                    zone_id=zone_aliases[zone],
                    metric=metric,
                    stored_value=stored,
                    reproduced_value=reproduced[metric],
                    difference=difference,
                    stored_source=source,
                )
            )
    return comparisons, warnings, signatures


def _summary_metric_columns(headers: dict[str, int]) -> dict[str, int]:
    candidates = {
        "event.reviewed_rows": "eventos",
        "event.bien": "precision de eventos",
        "event.bien_percentage": "% precision de eventos",
        "gender.bien": "precision de genero",
        "gender.bien_percentage": "% precision de genero",
        "age.bien": "precison de edad",
        "age.bien_percentage": "% precision de edad",
        "availability.identity_unknown_or_blank": "identity unknown",
        "availability.identity_unknown_or_blank_percentage": "% identity unknown",
        "availability.gender_unknown_or_blank": "genero unknown",
        "availability.gender_unknown_or_blank_percentage": "% genero unknown",
        "availability.age_zero_or_blank": "edad 0",
        "availability.age_zero_or_blank_percentage": "%edad 0",
    }
    return {metric: headers[label] for metric, label in candidates.items() if label in headers}


def _reproduced_zone_values(worksheet, headers, rows: list[int]) -> dict[str, float]:
    total = len(rows)
    event = _outcome(worksheet, headers, rows, "Event_audit")
    gender = _outcome(worksheet, headers, rows, "Gender_audit")
    age = _outcome(worksheet, headers, rows, "Age_audit")
    identity_missing = sum(
        worksheet.cell(row, headers["identity"]).value in (None, "", "unknown") for row in rows
    )
    gender_missing = sum(
        worksheet.cell(row, headers["gender"]).value in (None, "", "unknown") for row in rows
    )
    age_missing = sum(worksheet.cell(row, headers["age"]).value in (None, "", 0) for row in rows)

    def percentage(value: int) -> float:
        return 100 * value / total if total else 0.0

    return {
        "event.reviewed_rows": float(total),
        "event.bien": float(event.bien),
        "event.bien_percentage": percentage(event.bien),
        "gender.bien": float(gender.bien),
        "gender.bien_percentage": percentage(gender.bien),
        "age.bien": float(age.bien),
        "age.bien_percentage": percentage(age.bien),
        "availability.identity_unknown_or_blank": float(identity_missing),
        "availability.identity_unknown_or_blank_percentage": percentage(identity_missing),
        "availability.gender_unknown_or_blank": float(gender_missing),
        "availability.gender_unknown_or_blank_percentage": percentage(gender_missing),
        "availability.age_zero_or_blank": float(age_missing),
        "availability.age_zero_or_blank_percentage": percentage(age_missing),
    }


def _numeric_stored_value(value, *, percentage: bool) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    number = float(value)
    if percentage and abs(number) <= 1:
        number *= 100
    return round(number, 6)


def _normalize(value) -> str:
    text = unicodedata.normalize("NFKD", str(value).strip().lower())
    return "".join(character for character in text if not unicodedata.combining(character))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
