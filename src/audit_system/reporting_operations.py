"""Operational V5 facade over the durable V1--V4 reporting pipeline."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from audit_system.operator_generation import (
    OPERATOR_TECHNICAL_ORIGIN,
    OperatorGenerationRequest,
    processing_metadata_from_facts,
)
from audit_system.reporting_execution import (
    CapturedFailure,
    ExecutionHistoryPage,
    ExecutionHistoryQuery,
    ExecutionOutcome,
    OperatorRequestFacts,
    ReportingExecution,
    ReportingExecutionRegistry,
    ReportingExecutionSummary,
)
from audit_system.reporting_processing import (
    RESULT_STAGE,
    ReopenedReportingProcessing,
    ReportingProcessingPipeline,
)
from audit_system.reporting_publication import (
    ArtifactCurrentState,
    OutcomeRegistrationError,
    ReopenedReportingPublication,
    ReportingPublicationPipeline,
)


class ReportingOperationsError(Exception):
    """Base error for the operational reporting facade."""


class RetryNotAllowedError(ReportingOperationsError):
    """Raised when history does not permit a faithful explicit retry."""


class OperatorRequestCoherenceError(ReportingOperationsError):
    """Raised when V1 request facts and V3 processing context diverge."""


@dataclass(frozen=True, slots=True)
class OperationalFailure:
    """Allowlisted failure information safe for an operator surface."""

    stage: str
    category: str
    safe_message: str


@dataclass(frozen=True, slots=True)
class OperationalWarning:
    """One structured-result warning in its durable order."""

    code: str
    section_id: str | None
    message: str


@dataclass(frozen=True, slots=True)
class OperationalResultSummary:
    """The five V2-backed indicators approved for operator presentation."""

    reviewed_rows: int
    event_accuracy: float
    gender_accuracy: float
    age_accuracy: float
    warning_count: int
    warnings: tuple[OperationalWarning, ...]


@dataclass(frozen=True, slots=True)
class OperationalRequestContext:
    """Allowlisted declared request context safe for operator presentation."""

    store: str
    assignment_date: date
    responsible_auditor: str
    prepared_by: str
    reviewed_by: None
    product_service: str
    client: str | None
    event_date: date | None
    event_start_time: time | None
    event_end_time: time | None
    event_timezone: str | None
    reason: str | None
    declared_scope: str | None
    task_reference: str | None
    task_url: str | None
    reporting_readiness_declared: bool


@dataclass(frozen=True, slots=True)
class OperationalRetryEligibility:
    """Safe V5 decision about whether one historical execution may be retried."""

    retryable: bool
    safe_reason: str | None


@dataclass(frozen=True, slots=True)
class OperationalExecutionDetail:
    """Immutable allowlisted projection of one durable execution."""

    execution_id: str
    created_at: datetime
    requested_variant: str
    outcome: ExecutionOutcome | None
    failure: OperationalFailure | None
    last_attempted_stage: str | None
    checkpoints: tuple[str, ...]
    retry_of_execution_id: str | None
    artifact_state: ArtifactCurrentState | None
    result: OperationalResultSummary | None
    retry_eligibility: OperationalRetryEligibility
    request_context: OperationalRequestContext | None = None


@dataclass(frozen=True, slots=True)
class AvailableArtifactContent:
    """Verified HTML bytes and the only HTTP metadata exposed to web adapters."""

    content: bytes
    media_type: str
    download_name: str


@dataclass(frozen=True, slots=True)
class OperationalExecutionView:
    """Safe operational projection; durable authorities remain V1--V4."""

    execution: ReportingExecution
    artifact_registered: bool
    artifact_reference: str | None
    artifact_state: ArtifactCurrentState | None


class ReportingOperations:
    """Run and inspect the complete durable reporting workflow."""

    def __init__(
        self,
        *,
        storage_root: Path,
        processing: ReportingProcessingPipeline | None = None,
        publication: ReportingPublicationPipeline | None = None,
    ) -> None:
        self._registry = ReportingExecutionRegistry(archive_root=storage_root)
        self._processing = processing or ReportingProcessingPipeline(storage_root=storage_root)
        self._publication = publication or ReportingPublicationPipeline(storage_root=storage_root)

    def generate(
        self,
        *,
        workbook_reference: Path,
        requested_variant: str,
        metadata_reference: Path | None = None,
    ) -> OperationalExecutionView:
        return self._run(
            workbook_reference=workbook_reference,
            metadata_reference=metadata_reference,
            requested_variant=requested_variant,
            retry_of_execution_id=None,
        )

    def generate_operator(
        self,
        request: OperatorGenerationRequest,
        *,
        on_execution_created: Callable[[str], None] | None = None,
    ) -> OperationalExecutionView:
        """Run one typed operator request without accepting arbitrary web metadata."""

        declared_facts = request.declared_facts()
        expected_metadata = request.processing_metadata()
        processing = self._processing.execute(
            workbook_reference=request.workbook_reference,
            metadata_document=expected_metadata,
            requested_variant=request.requested_variant,
            technical_origin=OPERATOR_TECHNICAL_ORIGIN,
            operator_request=declared_facts,
            on_execution_created=on_execution_created,
        )
        if processing.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE:
            return self._from_processing(processing)
        if not _operator_processing_is_coherent(
            processing,
            declared_facts,
            expected_metadata,
        ):
            return self._capture_operator_coherence_failure(processing)
        return self._publish_processing(processing)

    def reopen(self, execution_id: str) -> OperationalExecutionView:
        execution = self._registry.get_execution(execution_id)
        if RESULT_STAGE in {checkpoint.stage for checkpoint in execution.checkpoints}:
            publication = self._publication.reopen(execution_id)
            _require_operator_context_coherence(execution, publication.processing)
            return self._from_publication(publication)
        processing = self._processing.reopen(execution_id)
        _require_operator_context_coherence(execution, processing)
        return self._from_processing(processing)

    def get_execution_detail(self, execution_id: str) -> OperationalExecutionDetail:
        """Return one safe operator projection without exposing durable records or paths."""

        execution = self._registry.get_execution(execution_id)
        if RESULT_STAGE in {checkpoint.stage for checkpoint in execution.checkpoints}:
            publication = self._publication.reopen(execution_id)
            processing = publication.processing
            artifact_state = publication.current_state
        else:
            processing = self._processing.reopen(execution_id)
            execution = processing.execution
            artifact_state = None
        _require_operator_context_coherence(execution, processing)
        return OperationalExecutionDetail(
            execution_id=execution.execution_id,
            created_at=execution.created_at,
            requested_variant=execution.requested_variant,
            outcome=execution.outcome,
            failure=_project_failure(execution.failure),
            last_attempted_stage=(
                execution.last_attempted_stage.stage
                if execution.last_attempted_stage is not None
                else None
            ),
            checkpoints=tuple(checkpoint.stage for checkpoint in execution.checkpoints),
            retry_of_execution_id=execution.retry_of_execution_id,
            artifact_state=artifact_state,
            result=_project_result(processing),
            retry_eligibility=_retry_eligibility(execution, processing),
            request_context=_project_request_context(execution),
        )

    def read_available_artifact(self, execution_id: str) -> AvailableArtifactContent:
        """Read one verified V4 artifact without exposing its internal reference or path."""

        execution = self._registry.get_execution(execution_id)
        if execution.operator_request is not None:
            publication = self._publication.reopen(execution_id)
            _require_operator_context_coherence(execution, publication.processing)
        artifact = self._publication.read_available_artifact(execution_id)
        return AvailableArtifactContent(
            content=artifact.content,
            media_type="text/html; charset=utf-8",
            download_name="audit-report.html",
        )

    def list_executions(self) -> tuple[ReportingExecutionSummary, ...]:
        return self._registry.list_executions()

    def query_execution_history(self, query: ExecutionHistoryQuery) -> ExecutionHistoryPage:
        """Return the V1-owned safe operator history projection."""

        return self._registry.query_execution_history(query)

    def retry(
        self,
        execution_id: str,
        *,
        technical_origin: Literal["CLI", "OPERATOR_EXPERIENCE"] = "CLI",
        on_execution_created: Callable[[str], None] | None = None,
    ) -> OperationalExecutionView:
        """Reprocess preserved parent inputs as one new immediate retry."""

        if technical_origin not in {"CLI", OPERATOR_TECHNICAL_ORIGIN}:
            raise ValueError("retry technical_origin is not supported")
        parent = self._registry.get_execution(execution_id)
        if parent.outcome is not ExecutionOutcome.CAPTURED_FAILURE:
            raise RetryNotAllowedError("Esta ejecución no es apta para reprocesamiento.")
        processing = self._processing_history(parent)
        eligibility = _retry_eligibility(parent, processing)
        if not eligibility.retryable:
            raise RetryNotAllowedError(eligibility.safe_reason or "Retry is not allowed.")
        assert processing.workbook_path is not None
        assert processing.evidence is not None
        metadata_reference = None
        if processing.evidence.metadata_was_supplied:
            assert processing.metadata_source_path is not None
            metadata_reference = processing.metadata_source_path
        return self._run(
            workbook_reference=processing.workbook_path,
            metadata_reference=metadata_reference,
            requested_variant=parent.requested_variant,
            retry_of_execution_id=parent.execution_id,
            operator_request=parent.operator_request,
            technical_origin=technical_origin,
            on_execution_created=on_execution_created,
        )

    def _run(
        self,
        *,
        workbook_reference: Path,
        metadata_reference: Path | None,
        requested_variant: str,
        retry_of_execution_id: str | None,
        operator_request: OperatorRequestFacts | None = None,
        technical_origin: Literal["CLI", "OPERATOR_EXPERIENCE"] = "CLI",
        on_execution_created: Callable[[str], None] | None = None,
    ) -> OperationalExecutionView:
        processing = self._processing.execute(
            workbook_reference=workbook_reference,
            metadata_reference=metadata_reference,
            requested_variant=requested_variant,
            technical_origin=technical_origin,
            retry_of_execution_id=retry_of_execution_id,
            operator_request=operator_request,
            on_execution_created=on_execution_created,
        )
        if processing.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE:
            return self._from_processing(processing)
        if operator_request is not None and not _operator_processing_is_coherent(
            processing,
            operator_request,
            processing_metadata_from_facts(operator_request),
        ):
            return self._capture_operator_coherence_failure(processing)
        return self._publish_processing(processing)

    def _capture_operator_coherence_failure(
        self,
        processing: ReopenedReportingProcessing,
    ) -> OperationalExecutionView:
        self._registry.record_failure(
            processing.execution.execution_id,
            stage=RESULT_STAGE,
            category="OPERATOR_REQUEST_COHERENCE_FAILURE",
            safe_message="No fue posible verificar el contexto declarado de la solicitud.",
            controlled_diagnostic="Los hechos V1 y el contexto efectivo V3 no coinciden.",
        )
        return self._from_processing(self._processing.reopen(processing.execution.execution_id))

    def _publish_processing(
        self, processing: ReopenedReportingProcessing
    ) -> OperationalExecutionView:
        try:
            publication = self._publication.publish(processing.execution.execution_id)
        except OutcomeRegistrationError:
            publication = self._publication.reopen(processing.execution.execution_id)
        return self._from_publication(publication)

    def _processing_history(self, execution: ReportingExecution) -> ReopenedReportingProcessing:
        if RESULT_STAGE in {checkpoint.stage for checkpoint in execution.checkpoints}:
            return self._publication.reopen(execution.execution_id).processing
        return self._processing.reopen(execution.execution_id)

    @staticmethod
    def _from_processing(processing: ReopenedReportingProcessing) -> OperationalExecutionView:
        return OperationalExecutionView(
            execution=processing.execution,
            artifact_registered=False,
            artifact_reference=None,
            artifact_state=None,
        )

    @staticmethod
    def _from_publication(publication: ReopenedReportingPublication) -> OperationalExecutionView:
        artifact = publication.artifact
        return OperationalExecutionView(
            execution=publication.processing.execution,
            artifact_registered=artifact is not None,
            artifact_reference=artifact.reference if artifact is not None else None,
            artifact_state=publication.current_state,
        )


def _project_failure(failure: CapturedFailure | None) -> OperationalFailure | None:
    if failure is None:
        return None
    return OperationalFailure(
        stage=failure.stage,
        category=failure.category,
        safe_message=failure.safe_message,
    )


def _retry_eligibility(
    execution: ReportingExecution,
    processing: ReopenedReportingProcessing,
) -> OperationalRetryEligibility:
    if execution.outcome is not ExecutionOutcome.CAPTURED_FAILURE:
        return OperationalRetryEligibility(
            retryable=False,
            safe_reason="Esta ejecución no es apta para reprocesamiento.",
        )
    if processing.workbook_path is None or processing.evidence is None:
        return OperationalRetryEligibility(
            retryable=False,
            safe_reason=("No están disponibles los datos históricos necesarios para reprocesar."),
        )
    if processing.evidence.metadata_was_supplied and processing.metadata_source_path is None:
        return OperationalRetryEligibility(
            retryable=False,
            safe_reason=("No están disponibles los datos históricos necesarios para reprocesar."),
        )
    return OperationalRetryEligibility(retryable=True, safe_reason=None)


def _project_result(
    processing: ReopenedReportingProcessing,
) -> OperationalResultSummary | None:
    if processing.structured_result is None:
        return None
    current = processing.structured_result.snapshot.current_audit
    warnings = tuple(
        OperationalWarning(
            code=warning.code,
            section_id=warning.section_id,
            message=warning.explanatory_text,
        )
        for warning in processing.structured_result.snapshot.warnings
    )
    return OperationalResultSummary(
        reviewed_rows=current.reviewed_rows,
        event_accuracy=current.global_metrics.event.bien_percentage,
        gender_accuracy=current.global_metrics.gender.bien_percentage,
        age_accuracy=current.global_metrics.age.bien_percentage,
        warning_count=len(warnings),
        warnings=warnings,
    )


def _project_request_context(execution: ReportingExecution) -> OperationalRequestContext | None:
    facts = execution.operator_request
    if facts is None:
        return None
    return OperationalRequestContext(
        store=facts.store,
        assignment_date=facts.assignment_date,
        responsible_auditor=facts.responsible_auditor,
        prepared_by=facts.prepared_by,
        reviewed_by=None,
        product_service=facts.product_service,
        client=facts.client,
        event_date=facts.event_date,
        event_start_time=facts.event_start_time,
        event_end_time=facts.event_end_time,
        event_timezone=facts.event_timezone,
        reason=facts.reason,
        declared_scope=facts.declared_scope,
        task_reference=facts.task_reference,
        task_url=_safe_http_url(facts.task_reference),
        reporting_readiness_declared=facts.reporting_readiness_declared,
    )


def _safe_http_url(value: str | None) -> str | None:
    if value is None or any(character.isspace() or ord(character) < 32 for character in value):
        return None
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or "\\" in parsed.netloc
    ):
        return None
    return value


def _operator_processing_is_coherent(
    processing: ReopenedReportingProcessing,
    facts: OperatorRequestFacts,
    expected_metadata: dict[str, str],
) -> bool:
    return (
        processing.execution.operator_request == facts
        and processing.evidence is not None
        and processing.evidence.effective_metadata == expected_metadata
    )


def _require_operator_context_coherence(
    execution: ReportingExecution, processing: ReopenedReportingProcessing
) -> None:
    facts = execution.operator_request
    if facts is None or processing.evidence is None:
        return
    effective = processing.evidence.effective_metadata
    if effective is not None and effective != processing_metadata_from_facts(facts):
        raise OperatorRequestCoherenceError(
            "Durable operator request facts do not match V3 processing context."
        )
