"""Typed Operator Experience generation request and in-process coordination."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path

from audit_system.reporting_execution import OperatorRequestFacts

IN_STORE_TRACKING = "People counting demo"
OPERATOR_TECHNICAL_ORIGIN = "OPERATOR_EXPERIENCE"
OPERATOR_VARIANTS = frozenset({"executive", "technical"})


class InvalidOperatorGenerationRequest(ValueError):
    """Raised before durable execution when an operator request is incomplete."""


@dataclass(frozen=True, slots=True)
class OperatorEventPeriod:
    """Optional period declared by the operator, without inferred values."""

    event_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    timezone: str | None = None


@dataclass(frozen=True, slots=True)
class OperatorGenerationRequest:
    """Closed, immutable request accepted by the Operator Experience seam."""

    workbook_reference: Path
    store: str
    assignment_date: date
    responsible_auditor: str
    prepared_by: str
    reporting_readiness_declared: bool
    requested_variant: str
    client: str | None = None
    event_period: OperatorEventPeriod | None = None
    reason: str | None = None
    declared_scope: str | None = None
    task_reference: str | None = None
    executive_summary: str | None = None
    visual_evidence: str | None = None
    product_service: str = field(default=IN_STORE_TRACKING, init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.workbook_reference, Path):
            raise InvalidOperatorGenerationRequest("workbook_reference must be a path")
        if self.workbook_reference.suffix.lower() != ".xlsx":
            raise InvalidOperatorGenerationRequest("workbook must use the .xlsx format")
        if not isinstance(self.assignment_date, date):
            raise InvalidOperatorGenerationRequest("assignment_date must be a date")
        for name, value in (
            ("store", self.store),
            ("responsible_auditor", self.responsible_auditor),
            ("prepared_by", self.prepared_by),
        ):
            if not value.strip():
                raise InvalidOperatorGenerationRequest(f"{name} is required")
        if not self.reporting_readiness_declared:
            raise InvalidOperatorGenerationRequest("reporting readiness must be declared")
        if self.requested_variant not in OPERATOR_VARIANTS:
            raise InvalidOperatorGenerationRequest("unsupported report variant")

    def declared_facts(self) -> OperatorRequestFacts:
        period = self.event_period
        return OperatorRequestFacts(
            store=self.store.strip(),
            assignment_date=self.assignment_date,
            responsible_auditor=self.responsible_auditor.strip(),
            prepared_by=self.prepared_by.strip(),
            product_service=self.product_service,
            client=_clean_optional(self.client),
            event_date=period.event_date if period is not None else None,
            event_start_time=period.start_time if period is not None else None,
            event_end_time=period.end_time if period is not None else None,
            event_timezone=(_clean_optional(period.timezone) if period is not None else None),
            reason=_clean_optional(self.reason),
            declared_scope=_clean_optional(self.declared_scope),
            task_reference=_clean_optional(self.task_reference),
            reporting_readiness_declared=True,
            executive_summary=_clean_optional(self.executive_summary),
            visual_evidence=_clean_optional(self.visual_evidence),
        )

    def processing_metadata(self) -> dict[str, str]:
        """Return the allowlisted V3 source document derived from this typed request."""

        return processing_metadata_from_facts(self.declared_facts())


def processing_metadata_from_facts(facts: OperatorRequestFacts) -> dict[str, str]:
    """Build the exact V3 metadata document for durable operator request facts."""

    metadata = {
        "tienda": facts.store,
        "fecha de asignacion": facts.assignment_date.isoformat(),
        "auditor responsable": facts.responsible_auditor,
        "elaborado por": facts.prepared_by,
        "producto": facts.product_service,
        "reporting readiness declared": "true",
    }
    optional = {
        "cliente": facts.client,
        "fecha de eventos": facts.event_date.isoformat() if facts.event_date is not None else None,
        "hora inicio de eventos": (
            facts.event_start_time.isoformat() if facts.event_start_time is not None else None
        ),
        "hora fin de eventos": (
            facts.event_end_time.isoformat() if facts.event_end_time is not None else None
        ),
        "timezone de eventos": facts.event_timezone,
        "motivo": facts.reason,
        "alcance informado": facts.declared_scope,
        "referencia de tarea": facts.task_reference,
        "resumen ejecutivo": facts.executive_summary,
        "evidencia visual": facts.visual_evidence,
    }
    metadata.update({key: value for key, value in optional.items() if value is not None})
    return metadata


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None
