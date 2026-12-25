"""Durable, substantive snapshot of the currently produced audit result."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from audit_system.completed_audit_report import CompletedAuditReportData

COMPLETED_AUDIT_RESULT_CONTRACT_ID = "audit-report.completed-audit-result/1"


class StructuredAuditResultError(Exception):
    """Base error for the durable structured-result contract."""


class MissingResultContractError(StructuredAuditResultError):
    """Raised when a durable result omits its contract identity."""


class UnsupportedResultContractError(StructuredAuditResultError):
    """Raised when a durable result uses an unknown contract identity."""


class CorruptStructuredResultError(StructuredAuditResultError):
    """Raised when a durable result is malformed or incomplete."""


class StructuredResultAlreadyExistsError(StructuredAuditResultError):
    """Raised when persistence would overwrite an existing result."""


@dataclass(frozen=True, slots=True)
class OutcomeMetricsSnapshot:
    bien: int
    mal: int
    bien_percentage: float


@dataclass(frozen=True, slots=True)
class AggregateMetricsSnapshot:
    event: OutcomeMetricsSnapshot
    gender: OutcomeMetricsSnapshot
    age: OutcomeMetricsSnapshot


@dataclass(frozen=True, slots=True)
class AvailabilitySnapshot:
    identity_unknown_or_blank: int
    gender_unknown_or_blank: int
    age_zero_or_blank: int


@dataclass(frozen=True, slots=True)
class ObservationDistributionSnapshot:
    observation_id: str
    rows: int


@dataclass(frozen=True, slots=True)
class ObservationSummarySnapshot:
    rows_with_observation: int
    rows_without_observation: int
    distinct_observations: int
    distribution: tuple[ObservationDistributionSnapshot, ...]


@dataclass(frozen=True, slots=True)
class SectionResultSnapshot:
    section_id: str
    reviewed_rows: int
    event: OutcomeMetricsSnapshot
    gender: OutcomeMetricsSnapshot
    age: OutcomeMetricsSnapshot
    identity_unknown_or_blank: int
    gender_unknown_or_blank: int
    age_zero_or_blank: int
    rows_with_observation: int
    rows_without_observation: int
    distinct_observations: int
    observation_frequencies: tuple[int, ...]
    summary_status: str
    observation_notes: tuple[str, ...] = ()
    sensor_mac: str = ""
    zone_name: str = ""


@dataclass(frozen=True, slots=True)
class CurrentAuditResultSnapshot:
    reviewed_rows: int
    global_metrics: AggregateMetricsSnapshot
    sections: tuple[SectionResultSnapshot, ...]
    availability: AvailabilitySnapshot
    observations: ObservationSummarySnapshot


@dataclass(frozen=True, slots=True)
class StoredMetricComparisonSnapshot:
    section_id: str
    zone_id: str
    metric: str
    stored_value: float | None
    reproduced_value: float
    difference: float | None
    stored_source: str


@dataclass(frozen=True, slots=True)
class ResultWarningSnapshot:
    code: str
    section_id: str | None
    explanatory_text: str


@dataclass(frozen=True, slots=True)
class CompletedAuditResultSnapshot:
    current_audit: CurrentAuditResultSnapshot
    comparisons: tuple[StoredMetricComparisonSnapshot, ...]
    warnings: tuple[ResultWarningSnapshot, ...]

    def semantically_equivalent_to(self, other: object) -> bool:
        if not isinstance(other, CompletedAuditResultSnapshot):
            return False
        return self._semantic_key() == other._semantic_key()

    def _semantic_key(self) -> tuple[object, ...]:
        return (
            _current_audit_semantic_key(self.current_audit),
            tuple(sorted(_comparison_semantic_key(item) for item in self.comparisons)),
            tuple(sorted(_warning_semantic_key(item) for item in self.warnings)),
        )


@dataclass(frozen=True, slots=True)
class ResultProvenanceSnapshot:
    source_filename: str
    source_sha256: str
    extracted_at: datetime


def _current_audit_semantic_key(current: CurrentAuditResultSnapshot) -> tuple[object, ...]:
    observations = current.observations
    return (
        current.reviewed_rows,
        _aggregate_semantic_key(current.global_metrics),
        tuple(sorted(_section_semantic_key(item) for item in current.sections)),
        (
            current.availability.identity_unknown_or_blank,
            current.availability.gender_unknown_or_blank,
            current.availability.age_zero_or_blank,
        ),
        (
            observations.rows_with_observation,
            observations.rows_without_observation,
            observations.distinct_observations,
            tuple(sorted((item.observation_id, item.rows) for item in observations.distribution)),
        ),
    )


def _aggregate_semantic_key(metrics: AggregateMetricsSnapshot) -> tuple[object, ...]:
    return tuple(
        (item.bien, item.mal, item.bien_percentage)
        for item in (metrics.event, metrics.gender, metrics.age)
    )


def _section_semantic_key(section: SectionResultSnapshot) -> tuple[object, ...]:
    return (
        section.section_id,
        section.reviewed_rows,
        (section.event.bien, section.event.mal, section.event.bien_percentage),
        (section.gender.bien, section.gender.mal, section.gender.bien_percentage),
        (section.age.bien, section.age.mal, section.age.bien_percentage),
        section.identity_unknown_or_blank,
        section.gender_unknown_or_blank,
        section.age_zero_or_blank,
        section.rows_with_observation,
        section.rows_without_observation,
        section.distinct_observations,
        tuple(sorted(section.observation_frequencies)),
        section.summary_status,
        tuple(sorted(section.observation_notes)),
        section.sensor_mac,
        section.zone_name,
    )


def _comparison_semantic_key(
    comparison: StoredMetricComparisonSnapshot,
) -> tuple[object, ...]:
    return (
        comparison.section_id,
        comparison.zone_id,
        comparison.metric,
        _optional_number_key(comparison.stored_value),
        comparison.reproduced_value,
        _optional_number_key(comparison.difference),
        comparison.stored_source,
    )


def _warning_semantic_key(warning: ResultWarningSnapshot) -> tuple[object, ...]:
    return (warning.code, _optional_string_key(warning.section_id))


def _optional_number_key(value: float | None) -> tuple[bool, float]:
    return (value is not None, value if value is not None else 0.0)


def _optional_string_key(value: str | None) -> tuple[bool, str]:
    return (value is not None, value or "")


@dataclass(frozen=True, slots=True)
class DurableCompletedAuditResult:
    contract_identity: str
    snapshot: CompletedAuditResultSnapshot
    provenance: ResultProvenanceSnapshot

    def semantically_equivalent_to(self, other: object) -> bool:
        return isinstance(
            other, DurableCompletedAuditResult
        ) and self.snapshot.semantically_equivalent_to(other.snapshot)


def completed_audit_result_from_report(
    report: CompletedAuditReportData,
) -> DurableCompletedAuditResult:
    """Project the current in-memory seam into the independent durable contract."""

    current = report.current_audit
    return DurableCompletedAuditResult(
        contract_identity=COMPLETED_AUDIT_RESULT_CONTRACT_ID,
        snapshot=CompletedAuditResultSnapshot(
            current_audit=CurrentAuditResultSnapshot(
                reviewed_rows=current.reviewed_rows,
                global_metrics=_aggregate_snapshot(current.global_metrics),
                sections=tuple(
                    SectionResultSnapshot(
                        section_id=section.section_id,
                        reviewed_rows=section.reviewed_rows,
                        event=_outcome_snapshot(section.event),
                        gender=_outcome_snapshot(section.gender),
                        age=_outcome_snapshot(section.age),
                        identity_unknown_or_blank=section.identity_unknown_or_blank,
                        gender_unknown_or_blank=section.gender_unknown_or_blank,
                        age_zero_or_blank=section.age_zero_or_blank,
                        rows_with_observation=section.rows_with_observation,
                        rows_without_observation=section.rows_without_observation,
                        distinct_observations=section.distinct_observations,
                        observation_frequencies=section.observation_frequencies,
                        summary_status=section.summary_status,
                        observation_notes=section.observation_notes,
                        sensor_mac=section.sensor_mac,
                        zone_name=section.zone_name,
                    )
                    for section in current.section_metrics
                ),
                availability=AvailabilitySnapshot(
                    identity_unknown_or_blank=current.availability.identity_unknown_or_blank,
                    gender_unknown_or_blank=current.availability.gender_unknown_or_blank,
                    age_zero_or_blank=current.availability.age_zero_or_blank,
                ),
                observations=ObservationSummarySnapshot(
                    rows_with_observation=current.observations.rows_with_observation,
                    rows_without_observation=current.observations.rows_without_observation,
                    distinct_observations=current.observations.distinct_observations,
                    distribution=tuple(
                        ObservationDistributionSnapshot(item.observation_id, item.rows)
                        for item in current.observations.distribution
                    ),
                ),
            ),
            comparisons=tuple(
                StoredMetricComparisonSnapshot(
                    section_id=item.section_id,
                    zone_id=item.zone_id,
                    metric=item.metric,
                    stored_value=item.stored_value,
                    reproduced_value=item.reproduced_value,
                    difference=item.difference,
                    stored_source=item.stored_source,
                )
                for item in report.stored_metric_comparison
            ),
            warnings=tuple(
                ResultWarningSnapshot(
                    code=warning.code,
                    section_id=warning.section_id,
                    explanatory_text=warning.message,
                )
                for warning in report.warnings
            ),
        ),
        provenance=ResultProvenanceSnapshot(
            source_filename=report.source.filename,
            source_sha256=report.source.sha256,
            extracted_at=report.source.extracted_at,
        ),
    )


def write_completed_audit_result(record: DurableCompletedAuditResult, destination: Path) -> None:
    """Persist a complete result without replacing an existing document."""

    document = asdict(record)
    document["provenance"]["extracted_at"] = record.provenance.extracted_at.isoformat()
    if record.contract_identity != COMPLETED_AUDIT_RESULT_CONTRACT_ID:
        raise UnsupportedResultContractError(
            f"Unsupported structured-result contract {record.contract_identity!r}."
        )
    try:
        serialized_document = json.dumps(
            document,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        _record_from_document(json.loads(serialized_document))
    except (KeyError, TypeError, ValueError) as error:
        raise CorruptStructuredResultError(
            "Structured result content is corrupt or incomplete."
        ) from error
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(serialized_document)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary_path, destination)
        _sync_directory(destination.parent)
    except FileExistsError as error:
        raise StructuredResultAlreadyExistsError(
            f"Structured result {destination.name!r} already exists."
        ) from error
    finally:
        temporary_path.unlink(missing_ok=True)


def read_completed_audit_result(source: Path) -> DurableCompletedAuditResult:
    """Reopen the historical result without recalculation."""

    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CorruptStructuredResultError(
            f"Structured result {source.name!r} cannot be read."
        ) from error
    if not isinstance(document, dict):
        raise CorruptStructuredResultError("Structured result must contain an object.")
    contract_identity = document.get("contract_identity")
    if contract_identity is None:
        raise MissingResultContractError("Structured result has no contract identity.")
    if contract_identity != COMPLETED_AUDIT_RESULT_CONTRACT_ID:
        raise UnsupportedResultContractError(
            f"Unsupported structured-result contract {contract_identity!r}."
        )
    try:
        return _record_from_document(document)
    except (KeyError, TypeError, ValueError) as error:
        raise CorruptStructuredResultError(
            "Structured result content is corrupt or incomplete."
        ) from error


def _outcome_snapshot(metrics) -> OutcomeMetricsSnapshot:
    return OutcomeMetricsSnapshot(
        bien=metrics.bien,
        mal=metrics.mal,
        bien_percentage=metrics.bien_percentage,
    )


def _aggregate_snapshot(metrics) -> AggregateMetricsSnapshot:
    return AggregateMetricsSnapshot(
        event=_outcome_snapshot(metrics.event),
        gender=_outcome_snapshot(metrics.gender),
        age=_outcome_snapshot(metrics.age),
    )


def _record_from_document(document: dict[str, object]) -> DurableCompletedAuditResult:
    _require_exact_fields(
        document,
        "structured result",
        {"contract_identity", "snapshot", "provenance"},
    )
    snapshot = _object(document["snapshot"], "snapshot")
    provenance = _object(document["provenance"], "provenance")
    _require_exact_fields(
        provenance,
        "provenance",
        {"source_filename", "source_sha256", "extracted_at"},
    )
    return DurableCompletedAuditResult(
        contract_identity=_identifier(document, "contract_identity"),
        snapshot=_snapshot_from_document(snapshot),
        provenance=ResultProvenanceSnapshot(
            source_filename=_identifier(provenance, "source_filename"),
            source_sha256=_identifier(provenance, "source_sha256"),
            extracted_at=_datetime(provenance, "extracted_at"),
        ),
    )


def _snapshot_from_document(document: dict[str, object]) -> CompletedAuditResultSnapshot:
    _require_exact_fields(
        document,
        "snapshot",
        {"current_audit", "comparisons", "warnings"},
    )
    current = _object(document["current_audit"], "current_audit")
    comparisons = _list(document["comparisons"], "comparisons")
    warnings = _list(document["warnings"], "warnings")
    return CompletedAuditResultSnapshot(
        current_audit=_current_audit_from_document(current),
        comparisons=tuple(
            _comparison_from_document(_object(item, "comparison")) for item in comparisons
        ),
        warnings=tuple(_warning_from_document(_object(item, "warning")) for item in warnings),
    )


def _current_audit_from_document(
    document: dict[str, object],
) -> CurrentAuditResultSnapshot:
    _require_exact_fields(
        document,
        "current audit",
        {"reviewed_rows", "global_metrics", "sections", "availability", "observations"},
    )
    global_metrics = _object(document["global_metrics"], "global_metrics")
    sections = _list(document["sections"], "sections")
    availability = _object(document["availability"], "availability")
    observations = _object(document["observations"], "observations")
    _require_exact_fields(
        availability,
        "availability",
        {"identity_unknown_or_blank", "gender_unknown_or_blank", "age_zero_or_blank"},
    )
    _require_exact_fields(
        observations,
        "observations",
        {
            "rows_with_observation",
            "rows_without_observation",
            "distinct_observations",
            "distribution",
        },
    )
    distribution = _list(observations["distribution"], "distribution")
    return CurrentAuditResultSnapshot(
        reviewed_rows=_count(document, "reviewed_rows"),
        global_metrics=_aggregate_from_document(global_metrics),
        sections=tuple(_section_from_document(_object(item, "section")) for item in sections),
        availability=AvailabilitySnapshot(
            identity_unknown_or_blank=_count(availability, "identity_unknown_or_blank"),
            gender_unknown_or_blank=_count(availability, "gender_unknown_or_blank"),
            age_zero_or_blank=_count(availability, "age_zero_or_blank"),
        ),
        observations=ObservationSummarySnapshot(
            rows_with_observation=_count(observations, "rows_with_observation"),
            rows_without_observation=_count(observations, "rows_without_observation"),
            distinct_observations=_count(observations, "distinct_observations"),
            distribution=tuple(
                _observation_distribution_from_document(
                    _object(item, "observation distribution item")
                )
                for item in distribution
            ),
        ),
    )


def _aggregate_from_document(document: dict[str, object]) -> AggregateMetricsSnapshot:
    _require_exact_fields(document, "global metrics", {"event", "gender", "age"})
    return AggregateMetricsSnapshot(
        event=_outcome_from_document(_object(document["event"], "event")),
        gender=_outcome_from_document(_object(document["gender"], "gender")),
        age=_outcome_from_document(_object(document["age"], "age")),
    )


def _outcome_from_document(document: dict[str, object]) -> OutcomeMetricsSnapshot:
    _require_exact_fields(document, "outcome metrics", {"bien", "mal", "bien_percentage"})
    return OutcomeMetricsSnapshot(
        bien=_count(document, "bien"),
        mal=_count(document, "mal"),
        bien_percentage=_number(document, "bien_percentage"),
    )


def _section_from_document(document: dict[str, object]) -> SectionResultSnapshot:
    _require_required_and_optional_fields(
        document,
        "section",
        {
            "section_id",
            "reviewed_rows",
            "event",
            "gender",
            "age",
            "identity_unknown_or_blank",
            "gender_unknown_or_blank",
            "age_zero_or_blank",
            "rows_with_observation",
            "rows_without_observation",
            "distinct_observations",
            "observation_frequencies",
            "summary_status",
        },
        {"observation_notes", "sensor_mac", "zone_name"},
    )
    frequencies = _list(document["observation_frequencies"], "observation_frequencies")
    observation_notes = _list(document.get("observation_notes", []), "observation_notes")
    return SectionResultSnapshot(
        section_id=_identifier(document, "section_id"),
        reviewed_rows=_count(document, "reviewed_rows"),
        event=_outcome_from_document(_object(document["event"], "event")),
        gender=_outcome_from_document(_object(document["gender"], "gender")),
        age=_outcome_from_document(_object(document["age"], "age")),
        identity_unknown_or_blank=_count(document, "identity_unknown_or_blank"),
        gender_unknown_or_blank=_count(document, "gender_unknown_or_blank"),
        age_zero_or_blank=_count(document, "age_zero_or_blank"),
        rows_with_observation=_count(document, "rows_with_observation"),
        rows_without_observation=_count(document, "rows_without_observation"),
        distinct_observations=_count(document, "distinct_observations"),
        observation_frequencies=tuple(_count_value(item) for item in frequencies),
        summary_status=_identifier(document, "summary_status"),
        observation_notes=tuple(
            _text_value(item, "observation note") for item in observation_notes
        ),
        sensor_mac=_string(document, "sensor_mac") if "sensor_mac" in document else "",
        zone_name=_string(document, "zone_name") if "zone_name" in document else "",
    )


def _comparison_from_document(
    document: dict[str, object],
) -> StoredMetricComparisonSnapshot:
    _require_exact_fields(
        document,
        "comparison",
        {
            "section_id",
            "zone_id",
            "metric",
            "stored_value",
            "reproduced_value",
            "difference",
            "stored_source",
        },
    )
    return StoredMetricComparisonSnapshot(
        section_id=_identifier(document, "section_id"),
        zone_id=_identifier(document, "zone_id"),
        metric=_identifier(document, "metric"),
        stored_value=_optional_number(document, "stored_value"),
        reproduced_value=_number(document, "reproduced_value"),
        difference=_optional_number(document, "difference"),
        stored_source=_identifier(document, "stored_source"),
    )


def _warning_from_document(document: dict[str, object]) -> ResultWarningSnapshot:
    _require_exact_fields(
        document,
        "warning",
        {"code", "section_id", "explanatory_text"},
    )
    return ResultWarningSnapshot(
        code=_identifier(document, "code"),
        section_id=_optional_identifier(document, "section_id"),
        explanatory_text=_string(document, "explanatory_text"),
    )


def _observation_distribution_from_document(
    document: dict[str, object],
) -> ObservationDistributionSnapshot:
    _require_exact_fields(document, "observation distribution item", {"observation_id", "rows"})
    return ObservationDistributionSnapshot(
        observation_id=_identifier(document, "observation_id"),
        rows=_count(document, "rows"),
    )


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    return value


def _require_exact_fields(
    document: dict[str, object],
    label: str,
    expected: set[str],
) -> None:
    actual = set(document)
    if actual != expected:
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        raise ValueError(
            f"{label} fields do not match the contract; missing={missing}, unexpected={unexpected}"
        )


def _require_required_and_optional_fields(
    document: dict[str, object],
    label: str,
    required: set[str],
    optional: set[str],
) -> None:
    actual = set(document)
    missing = sorted(required - actual)
    unexpected = sorted(actual - required - optional)
    if missing or unexpected:
        raise ValueError(
            f"{label} fields do not match the contract; missing={missing}, unexpected={unexpected}"
        )


def _list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise TypeError(f"{label} must be a list")
    return value


def _string(document: dict[str, object], field: str) -> str:
    return _text_value(document[field], field)


def _text_value(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    return value


def _identifier(document: dict[str, object], field: str) -> str:
    value = _string(document, field)
    if not value.strip():
        raise ValueError(f"{field} must be non-blank")
    return value


def _optional_identifier(document: dict[str, object], field: str) -> str | None:
    if document[field] is None:
        return None
    return _identifier(document, field)


def _count(document: dict[str, object], field: str) -> int:
    return _count_value(document[field])


def _count_value(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError("count must be a non-negative integer")
    return value


def _number(document: dict[str, object], field: str) -> float:
    value = document[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _optional_number(document: dict[str, object], field: str) -> float | None:
    if document[field] is None:
        return None
    return _number(document, field)


def _datetime(document: dict[str, object], field: str) -> datetime:
    value = _string(document, field)
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone")
    return instant


def _sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
