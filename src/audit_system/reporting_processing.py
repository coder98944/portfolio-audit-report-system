"""Traceable V3 processing from an interpretable request to a durable result."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from base64 import urlsafe_b64encode
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from audit_system.completed_audit_report import CompletedAuditReportData, extract_completed_audit
from audit_system.reporting_execution import (
    ExecutionOutcome,
    OperatorRequestFacts,
    ReportingExecution,
    ReportingExecutionRegistry,
    ReportingExecutionSummary,
    StageAttempt,
)
from audit_system.reporting_metadata import (
    METADATA_TRANSFORMATION_ID,
    normalize_reporting_metadata,
)
from audit_system.structured_audit_result import (
    COMPLETED_AUDIT_RESULT_CONTRACT_ID,
    DurableCompletedAuditResult,
    StructuredAuditResultError,
    completed_audit_result_from_report,
    read_completed_audit_result,
    write_completed_audit_result,
)

REPORTING_PROCESSING_EVIDENCE_CONTRACT_ID = "audit-report.reporting-processing.evidence/3"
PROCESSING_IMPLEMENTATION_ID = "audit_system.completed-audit-report.extract-completed-audit/1"

WORKBOOK_STAGE = "workbook_preservation"
METADATA_STAGE = "metadata_interpretation"
RESULT_STAGE = "structured_result_registration"


class ReportingProcessingError(Exception):
    """Base error for V3 processing evidence."""


class CorruptProcessingEvidenceError(ReportingProcessingError):
    """Raised when durable V3 evidence cannot be safely reopened."""


class _ProcessingEvidenceNotFoundError(ReportingProcessingError):
    pass


@dataclass(frozen=True, slots=True)
class PreservedFileEvidence:
    reference: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ReportingProcessingEvidence:
    contract_identity: str
    execution_id: str
    metadata_was_supplied: bool
    workbook: PreservedFileEvidence | None
    metadata_source: PreservedFileEvidence | None
    effective_metadata: dict[str, str] | None
    structured_result_reference: str | None
    input_contract_evaluation_performed: bool
    business_approval_asserted: bool
    component_identities_sha256: str


@dataclass(frozen=True, slots=True)
class ReopenedReportingProcessing:
    execution: ReportingExecution
    evidence: ReportingProcessingEvidence | None
    workbook_path: Path | None
    metadata_source_path: Path | None
    structured_result: DurableCompletedAuditResult | None


class ReportingProcessingPipeline:
    """Internal V3 orchestrator; it deliberately has no rendering or CLI policy."""

    def __init__(
        self,
        *,
        storage_root: Path,
        extractor: Callable[[Path], CompletedAuditReportData] | None = None,
        processing_implementation_identity: str | None = None,
        metadata_transformer: Callable[[Mapping[str, object] | None], dict[str, str]] | None = None,
        metadata_transformation_identity: str | None = None,
        result_adapter: Callable[
            [CompletedAuditReportData], DurableCompletedAuditResult
        ] = completed_audit_result_from_report,
        result_writer: Callable[
            [DurableCompletedAuditResult, Path], None
        ] = write_completed_audit_result,
        file_hasher: Callable[[Path], str] | None = None,
        execution_id_factory: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._storage_root = storage_root
        self._registry = ReportingExecutionRegistry(
            archive_root=storage_root,
            execution_id_factory=execution_id_factory,
            clock=clock,
        )
        self._extractor = extract_completed_audit if extractor is None else extractor
        self._processing_implementation_identity = (
            PROCESSING_IMPLEMENTATION_ID
            if extractor is None
            else processing_implementation_identity
        )
        self._metadata_transformer = (
            normalize_reporting_metadata if metadata_transformer is None else metadata_transformer
        )
        self._metadata_transformation_identity = (
            METADATA_TRANSFORMATION_ID
            if metadata_transformer is None
            else metadata_transformation_identity
        )
        self._result_adapter = result_adapter
        self._result_writer = result_writer
        self._file_hasher = file_hasher or _sha256

    def execute(
        self,
        *,
        workbook_reference: Path,
        requested_variant: str,
        technical_origin: str,
        metadata_reference: Path | None = None,
        metadata_document: Mapping[str, object] | None = None,
        declared_initiator: str | None = None,
        retry_of_execution_id: str | None = None,
        supplied_identities: Mapping[str, str] | None = None,
        operator_request: OperatorRequestFacts | None = None,
        on_execution_created: Callable[[str], None] | None = None,
    ) -> ReopenedReportingProcessing:
        if metadata_reference is not None and metadata_document is not None:
            raise ValueError("metadata_reference and metadata_document are mutually exclusive")
        if metadata_document is not None:
            metadata_document = dict(metadata_document)
        identities = self._processing_identities(supplied_identities)
        execution = self._registry.create_execution(
            technical_origin=technical_origin,
            requested_variant=requested_variant,
            declared_initiator=declared_initiator,
            supplied_identities=identities,
            retry_of_execution_id=retry_of_execution_id,
            operator_request=operator_request,
        )
        execution_id = execution.execution_id
        if on_execution_created is not None:
            on_execution_created(execution_id)
        evidence = ReportingProcessingEvidence(
            contract_identity=REPORTING_PROCESSING_EVIDENCE_CONTRACT_ID,
            execution_id=execution_id,
            metadata_was_supplied=(metadata_reference is not None or metadata_document is not None),
            workbook=None,
            metadata_source=None,
            effective_metadata=None,
            structured_result_reference=None,
            input_contract_evaluation_performed=False,
            business_approval_asserted=False,
            component_identities_sha256=_component_identity_fingerprint(identities),
        )

        self._registry.record_stage_attempt(execution_id, WORKBOOK_STAGE)
        try:
            self._write_new_evidence(evidence)
        except OSError:
            self._registry.record_failure(
                execution_id,
                stage=WORKBOOK_STAGE,
                category="PROCESSING_EVIDENCE_INITIALIZATION_FAILURE",
                safe_message="No fue posible iniciar la evidencia durable de procesamiento.",
                controlled_diagnostic="El sidecar inicial no pudo registrarse.",
            )
            return self.reopen(execution_id)
        try:
            preserved_workbook = self._preserve_file(execution_id, "workbook", workbook_reference)
            try:
                workbook_hash = self._file_hasher(preserved_workbook)
            except Exception as error:
                raise _HashingFailure from error
        except FileNotFoundError:
            return self._capture_failure(
                execution_id,
                WORKBOOK_STAGE,
                "WORKBOOK_NOT_FOUND",
                "El workbook solicitado no está disponible.",
                "La preservación no encontró una fuente legible.",
            )
        except PermissionError:
            return self._capture_failure(
                execution_id,
                WORKBOOK_STAGE,
                "WORKBOOK_ACCESS_DENIED",
                "No fue posible acceder al workbook solicitado.",
                "La preservación fue rechazada por el almacenamiento local.",
            )
        except _HashingFailure:
            return self._capture_failure(
                execution_id,
                WORKBOOK_STAGE,
                "WORKBOOK_HASH_FAILURE",
                "No fue posible identificar la copia histórica del workbook.",
                "El cálculo SHA-256 de la copia preservada no pudo completarse.",
            )
        except OSError:
            return self._capture_failure(
                execution_id,
                WORKBOOK_STAGE,
                "WORKBOOK_PRESERVATION_FAILURE",
                "No fue posible preservar el workbook solicitado.",
                "La copia histórica o su hash no pudo completarse.",
            )
        evidence = replace(
            evidence,
            workbook=PreservedFileEvidence(
                reference=self._reference(preserved_workbook), sha256=workbook_hash
            ),
        )
        evidence_failure = self._register_evidence(execution_id, WORKBOOK_STAGE, evidence)
        if evidence_failure is not None:
            return evidence_failure
        lifecycle_failure = self._record_checkpoint(execution_id, WORKBOOK_STAGE)
        if lifecycle_failure is not None:
            return lifecycle_failure

        self._registry.record_stage_attempt(execution_id, METADATA_STAGE)
        try:
            if metadata_reference is None and metadata_document is None:
                effective_metadata = self._metadata_transformer(None)
            else:
                try:
                    preserved_metadata = (
                        self._preserve_metadata_document(execution_id, metadata_document)
                        if metadata_document is not None
                        else self._preserve_file(execution_id, "metadata", metadata_reference)
                    )
                except (FileNotFoundError, PermissionError):
                    raise
                except OSError as error:
                    raise _MetadataPreservationFailure from error
                try:
                    metadata_hash = self._file_hasher(preserved_metadata)
                except Exception as error:
                    raise _HashingFailure from error
                evidence = replace(
                    evidence,
                    metadata_source=PreservedFileEvidence(
                        reference=self._reference(preserved_metadata), sha256=metadata_hash
                    ),
                )
                evidence_failure = self._register_evidence(execution_id, METADATA_STAGE, evidence)
                if evidence_failure is not None:
                    return evidence_failure
                document = (
                    dict(metadata_document)
                    if metadata_document is not None
                    else self._read_metadata_document(preserved_metadata)
                )
                effective_metadata = self._metadata_transformer(document)
            _validate_effective_metadata(effective_metadata)
            if metadata_reference is None and metadata_document is None and effective_metadata:
                raise ValueError("absent metadata must remain empty")
            evidence = replace(evidence, effective_metadata=dict(effective_metadata))
            evidence_failure = self._register_evidence(execution_id, METADATA_STAGE, evidence)
            if evidence_failure is not None:
                return evidence_failure
            lifecycle_failure = self._record_checkpoint(execution_id, METADATA_STAGE)
            if lifecycle_failure is not None:
                return lifecycle_failure
        except FileNotFoundError:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_NOT_FOUND",
                "La metadata suministrada no está disponible.",
                "La fuente de metadata no pudo preservarse.",
            )
        except PermissionError:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_ACCESS_DENIED",
                "No fue posible acceder a la metadata suministrada.",
                "El almacenamiento local rechazó la operación de metadata.",
            )
        except _HashingFailure:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_HASH_FAILURE",
                "No fue posible identificar la copia histórica de metadata.",
                "El cálculo SHA-256 de la metadata preservada no pudo completarse.",
            )
        except _MetadataPreservationFailure:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_PRESERVATION_FAILURE",
                "No fue posible preservar la metadata suministrada.",
                "La copia histórica de metadata no pudo completarse.",
            )
        except UnicodeDecodeError:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_NOT_UTF8",
                "La metadata suministrada no es UTF-8 válida.",
                "La interpretación UTF-8 de la copia histórica falló.",
            )
        except json.JSONDecodeError:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_INVALID_JSON",
                "La metadata suministrada no contiene JSON válido.",
                "El parser JSON rechazó la copia histórica.",
            )
        except _InvalidMetadataTopLevel:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_TOP_LEVEL_INVALID",
                "La metadata suministrada debe contener un objeto JSON.",
                "El valor JSON superior no es un mapping.",
            )
        except (OSError, TypeError, ValueError):
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_TRANSFORMATION_FAILURE",
                "No fue posible preservar o transformar la metadata.",
                "La frontera de metadata no produjo un snapshot efectivo válido.",
            )
        except Exception:
            return self._capture_failure(
                execution_id,
                METADATA_STAGE,
                "METADATA_TRANSFORMATION_FAILURE",
                "No fue posible transformar la metadata suministrada.",
                "La transformación identificada terminó de forma controlada.",
            )

        self._registry.record_stage_attempt(execution_id, RESULT_STAGE)
        try:
            report = self._extractor(preserved_workbook)
        except Exception:
            return self._capture_failure(
                execution_id,
                RESULT_STAGE,
                "EXTRACTION_FAILURE",
                "No fue posible extraer el resultado del workbook preservado.",
                "El extractor identificado terminó de forma controlada.",
            )
        try:
            structured_result = self._result_adapter(report)
        except Exception:
            return self._capture_failure(
                execution_id,
                RESULT_STAGE,
                "RESULT_CONSTRUCTION_FAILURE",
                "No fue posible construir el resultado estructurado.",
                "El adapter del contrato estructurado rechazó la salida del extractor.",
            )
        result_path = self._execution_directory(execution_id) / "structured-result.json"
        try:
            self._result_writer(structured_result, result_path)
        except Exception:
            return self._capture_failure(
                execution_id,
                RESULT_STAGE,
                "RESULT_PERSISTENCE_FAILURE",
                "No fue posible persistir el resultado estructurado.",
                "El registro durable del resultado no pudo completarse.",
            )
        evidence = replace(evidence, structured_result_reference=self._reference(result_path))
        evidence_failure = self._register_evidence(execution_id, RESULT_STAGE, evidence)
        if evidence_failure is not None:
            return evidence_failure
        lifecycle_failure = self._record_checkpoint(execution_id, RESULT_STAGE)
        if lifecycle_failure is not None:
            return lifecycle_failure
        return self.reopen(execution_id)

    def reopen(self, execution_id: str) -> ReopenedReportingProcessing:
        execution = self._registry.get_execution(execution_id)
        return self._reopen_execution(execution)

    def reopen_for_extension(
        self,
        execution_id: str,
        *,
        allowed_extension_stages: frozenset[str] = frozenset(),
    ) -> ReopenedReportingProcessing:
        """Reopen complete V3 evidence while preserving later V1 lifecycle state."""

        execution = self._registry.get_execution(execution_id)
        expected = (WORKBOOK_STAGE, METADATA_STAGE, RESULT_STAGE)
        if tuple(item.stage for item in execution.checkpoints[:3]) != expected:
            raise CorruptProcessingEvidenceError(
                "A later reporting boundary requires all registered V3 checkpoints."
            )
        if execution.last_attempted_stage is None:
            raise CorruptProcessingEvidenceError(
                "A complete V3 history requires a recorded attempted stage."
            )
        allowed_attempted_stages = {RESULT_STAGE, *allowed_extension_stages}
        if execution.last_attempted_stage.stage not in allowed_attempted_stages:
            raise CorruptProcessingEvidenceError(
                "Later reporting history contradicts the completed V3 boundary."
            )
        result_checkpoint = execution.checkpoints[2]
        v3_lifecycle_projection = replace(
            execution,
            last_attempted_stage=StageAttempt(
                stage=RESULT_STAGE,
                recorded_at=result_checkpoint.recorded_at,
            ),
            checkpoints=execution.checkpoints[:3],
            outcome=None,
            outcome_recorded_at=None,
            failure=None,
        )
        reopened = self._reopen_execution(v3_lifecycle_projection)
        return replace(reopened, execution=execution)

    def _reopen_execution(self, execution: ReportingExecution) -> ReopenedReportingProcessing:
        execution_id = execution.execution_id
        self._validate_execution_identities(execution)
        self._resolved_execution_namespace(execution_id)
        try:
            evidence = self._read_evidence(execution_id)
        except _ProcessingEvidenceNotFoundError:
            if self._allows_missing_initial_sidecar(execution):
                return ReopenedReportingProcessing(
                    execution=execution,
                    evidence=None,
                    workbook_path=None,
                    metadata_source_path=None,
                    structured_result=None,
                )
            raise CorruptProcessingEvidenceError(
                "Processing evidence required by this execution is missing."
            ) from None
        self._validate_cross_invariants(execution, evidence)
        workbook_path = (
            self._resolve_execution_reference(execution_id, evidence.workbook.reference, "workbook")
            if evidence.workbook is not None
            else None
        )
        metadata_path = (
            self._resolve_execution_reference(
                execution_id, evidence.metadata_source.reference, "metadata"
            )
            if evidence.metadata_source is not None
            else None
        )
        if workbook_path is not None:
            self._verify_preserved_file(workbook_path, evidence.workbook)
        if metadata_path is not None:
            self._verify_preserved_file(metadata_path, evidence.metadata_source)
        durable_result = None
        if evidence.structured_result_reference is not None:
            result_path = self._resolve_execution_reference(
                execution_id, evidence.structured_result_reference, "result"
            )
            try:
                durable_result = read_completed_audit_result(result_path)
            except StructuredAuditResultError as error:
                raise CorruptProcessingEvidenceError(
                    "Referenced structured result cannot be safely reopened."
                ) from error
            if (
                evidence.workbook is None
                or durable_result.provenance.source_sha256 != evidence.workbook.sha256
            ):
                raise CorruptProcessingEvidenceError(
                    "Structured result provenance does not match the preserved workbook."
                )
            result_identity = _identity_map(execution)["structured_result_contract"]
            if durable_result.contract_identity != result_identity:
                raise CorruptProcessingEvidenceError(
                    "Structured result identity contradicts the execution identity."
                )
        registered_result = (
            durable_result
            if RESULT_STAGE in {item.stage for item in execution.checkpoints}
            else None
        )
        return ReopenedReportingProcessing(
            execution=execution,
            evidence=evidence,
            workbook_path=workbook_path,
            metadata_source_path=metadata_path,
            structured_result=registered_result,
        )

    def list_executions(self) -> tuple[ReportingExecutionSummary, ...]:
        return self._registry.list_executions()

    def _register_evidence(
        self,
        execution_id: str,
        stage: str,
        evidence: ReportingProcessingEvidence,
    ) -> ReopenedReportingProcessing | None:
        try:
            self._write_evidence(evidence)
        except OSError:
            return self._capture_failure(
                execution_id,
                stage,
                "PROCESSING_EVIDENCE_REGISTRATION_FAILURE",
                "No fue posible registrar evidencia durable de procesamiento.",
                "El sidecar no pudo registrar la evidencia ya producida.",
            )
        return None

    def _record_checkpoint(
        self, execution_id: str, stage: str
    ) -> ReopenedReportingProcessing | None:
        try:
            self._registry.record_checkpoint(execution_id, stage)
        except Exception:
            return self._capture_failure(
                execution_id,
                stage,
                "LIFECYCLE_REGISTRATION_FAILURE",
                "La evidencia fue producida, pero no pudo registrarse su checkpoint.",
                "El registro V1 del lifecycle no pudo documentar la frontera completada.",
            )
        return None

    def _processing_identities(
        self,
        supplied: Mapping[str, str] | None,
    ) -> dict[str, str]:
        if self._processing_implementation_identity is None:
            raise ValueError("An alternative extractor requires an explicit backed identity.")
        if self._metadata_transformation_identity is None:
            raise ValueError(
                "An alternative metadata transformer requires an explicit backed identity."
            )
        identities = dict(supplied or {})
        if any("renderer" in name.casefold() for name in identities):
            raise ValueError("Renderer implementation identities belong to a later boundary.")
        required = {
            "processing_implementation": self._processing_implementation_identity,
            "metadata_transformation": self._metadata_transformation_identity,
            "structured_result_contract": COMPLETED_AUDIT_RESULT_CONTRACT_ID,
        }
        conflicts = {
            name
            for name, value in required.items()
            if name in identities and identities[name] != value
        }
        if conflicts:
            raise ValueError("Caller identities conflict with the V3 processing components.")
        identities.update(required)
        placeholders = {"unknown", "current", "default"}
        if any(value.strip().casefold() in placeholders for value in identities.values()):
            raise ValueError("Placeholder identities are not durable component identities.")
        return identities

    def _capture_failure(
        self,
        execution_id: str,
        stage: str,
        category: str,
        safe_message: str,
        controlled_diagnostic: str,
    ) -> ReopenedReportingProcessing:
        self._registry.record_failure(
            execution_id,
            stage=stage,
            category=category,
            safe_message=safe_message,
            controlled_diagnostic=controlled_diagnostic,
        )
        return self.reopen(execution_id)

    @staticmethod
    def _allows_missing_initial_sidecar(execution: ReportingExecution) -> bool:
        return (
            execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
            and execution.failure is not None
            and execution.failure.category == "PROCESSING_EVIDENCE_INITIALIZATION_FAILURE"
            and execution.failure.stage == WORKBOOK_STAGE
            and execution.last_attempted_stage is not None
            and execution.last_attempted_stage.stage == WORKBOOK_STAGE
            and execution.checkpoints == ()
        )

    @staticmethod
    def _validate_execution_identities(execution: ReportingExecution) -> None:
        identities = _identity_map(execution)
        required = {
            "processing_implementation",
            "metadata_transformation",
            "structured_result_contract",
        }
        if not required.issubset(identities):
            raise CorruptProcessingEvidenceError(
                "Execution is missing a required V3 component identity."
            )
        if identities["structured_result_contract"] != COMPLETED_AUDIT_RESULT_CONTRACT_ID:
            raise CorruptProcessingEvidenceError(
                "Execution structured-result identity is incompatible with V2."
            )
        placeholders = {"unknown", "current", "default"}
        if any(identities[name].strip().casefold() in placeholders for name in required):
            raise CorruptProcessingEvidenceError(
                "Execution contains a placeholder component identity."
            )

    @staticmethod
    def _validate_cross_invariants(
        execution: ReportingExecution, evidence: ReportingProcessingEvidence
    ) -> None:
        if evidence.input_contract_evaluation_performed:
            raise CorruptProcessingEvidenceError(
                "Processing evidence contains an incompatible contract assertion."
            )
        if evidence.business_approval_asserted:
            raise CorruptProcessingEvidenceError(
                "Processing evidence contains an incompatible approval assertion."
            )
        checkpoint_stages = tuple(item.stage for item in execution.checkpoints)
        expected_order = (WORKBOOK_STAGE, METADATA_STAGE, RESULT_STAGE)
        if checkpoint_stages != expected_order[: len(checkpoint_stages)]:
            raise CorruptProcessingEvidenceError(
                "Execution checkpoints contradict the V3 processing order."
            )
        if execution.outcome is ExecutionOutcome.SUCCESS:
            raise CorruptProcessingEvidenceError(
                "V3 processing cannot contain a final success outcome."
            )
        attempted_stage = (
            execution.last_attempted_stage.stage
            if execution.last_attempted_stage is not None
            else None
        )
        if attempted_stage not in expected_order:
            raise CorruptProcessingEvidenceError(
                "Execution attempted stage is incompatible with V3."
            )
        if checkpoint_stages and expected_order.index(attempted_stage) < len(checkpoint_stages) - 1:
            raise CorruptProcessingEvidenceError(
                "Execution attempted stage precedes its durable checkpoints."
            )
        attempted_index = expected_order.index(attempted_stage)
        if attempted_index > len(checkpoint_stages):
            raise CorruptProcessingEvidenceError(
                "Execution attempted stage skips an unrecorded V3 frontier."
            )
        if execution.failure is not None and execution.failure.stage != attempted_stage:
            raise CorruptProcessingEvidenceError(
                "Execution failure stage contradicts its attempted stage."
            )
        checkpoints = set(checkpoint_stages)
        if WORKBOOK_STAGE in checkpoints and evidence.workbook is None:
            raise CorruptProcessingEvidenceError(
                "Workbook checkpoint has no preserved workbook evidence."
            )
        if evidence.workbook is None and (
            evidence.metadata_source is not None
            or evidence.effective_metadata is not None
            or evidence.structured_result_reference is not None
        ):
            raise CorruptProcessingEvidenceError(
                "Processing evidence exists beyond missing workbook evidence."
            )
        if not evidence.metadata_was_supplied:
            if evidence.metadata_source is not None:
                raise CorruptProcessingEvidenceError(
                    "Absent metadata cannot have preserved source evidence."
                )
            if evidence.effective_metadata not in (None, {}):
                raise CorruptProcessingEvidenceError(
                    "Absent metadata cannot produce supplied effective values."
                )
        elif evidence.effective_metadata is not None and evidence.metadata_source is None:
            raise CorruptProcessingEvidenceError(
                "Effective metadata has no preserved supplied source."
            )
        metadata_evidence_started = (
            evidence.metadata_source is not None or evidence.effective_metadata is not None
        )
        if metadata_evidence_started and (
            WORKBOOK_STAGE not in checkpoints
            or attempted_index < expected_order.index(METADATA_STAGE)
        ):
            raise CorruptProcessingEvidenceError(
                "Durable metadata source or effective evidence precedes its V3 frontier."
            )
        if METADATA_STAGE in checkpoints:
            if evidence.effective_metadata is None:
                raise CorruptProcessingEvidenceError(
                    "Metadata checkpoint has no effective metadata evidence."
                )
            if evidence.metadata_was_supplied and evidence.metadata_source is None:
                raise CorruptProcessingEvidenceError(
                    "Metadata checkpoint has no preserved supplied source."
                )
        if RESULT_STAGE in checkpoints and evidence.structured_result_reference is None:
            raise CorruptProcessingEvidenceError(
                "Structured-result checkpoint has no V2 reference."
            )
        if evidence.structured_result_reference is not None and evidence.workbook is None:
            raise CorruptProcessingEvidenceError(
                "Structured result has no preserved workbook evidence."
            )
        completed_evidence_frontier = 0
        if evidence.workbook is not None:
            completed_evidence_frontier = 1
        if evidence.effective_metadata is not None:
            completed_evidence_frontier = 2
        if evidence.structured_result_reference is not None:
            completed_evidence_frontier = 3
        reached_evidence_frontier = completed_evidence_frontier
        if evidence.metadata_source is not None:
            reached_evidence_frontier = max(reached_evidence_frontier, 2)
        if reached_evidence_frontier > len(checkpoint_stages) + 1:
            raise CorruptProcessingEvidenceError(
                "Partial evidence skips an unrecorded V3 processing frontier."
            )
        if reached_evidence_frontier == len(checkpoint_stages) + 1 and attempted_index != len(
            checkpoint_stages
        ):
            raise CorruptProcessingEvidenceError(
                "Partial evidence contradicts the attempted V3 frontier."
            )
        if evidence.component_identities_sha256 != _component_identity_fingerprint(
            _identity_map(execution)
        ):
            raise CorruptProcessingEvidenceError(
                "Execution component identities contradict processing evidence."
            )
        source_only_metadata_evidence = (
            evidence.metadata_source is not None and evidence.effective_metadata is None
        )
        if source_only_metadata_evidence and execution.failure is not None:
            valid_source_only_failures = {
                "METADATA_NOT_FOUND",
                "METADATA_ACCESS_DENIED",
                "METADATA_NOT_UTF8",
                "METADATA_INVALID_JSON",
                "METADATA_TOP_LEVEL_INVALID",
                "METADATA_TRANSFORMATION_FAILURE",
                "PROCESSING_EVIDENCE_REGISTRATION_FAILURE",
            }
            if (
                execution.failure.category not in valid_source_only_failures
                or execution.failure.stage != METADATA_STAGE
            ):
                raise CorruptProcessingEvidenceError(
                    "Source-only partial metadata evidence contradicts its captured failure."
                )
        if completed_evidence_frontier > len(checkpoint_stages) and execution.failure is not None:
            expected_partial_stage = expected_order[len(checkpoint_stages)]
            if (
                execution.failure.category
                not in {
                    "LIFECYCLE_REGISTRATION_FAILURE",
                    "PROCESSING_EVIDENCE_REGISTRATION_FAILURE",
                }
                or execution.failure.stage != expected_partial_stage
            ):
                raise CorruptProcessingEvidenceError(
                    "Partial evidence contradicts the captured execution failure."
                )

    def _preserve_file(self, execution_id: str, kind: str, source: Path) -> Path:
        target_directory = self._execution_directory(execution_id) / kind
        target_directory.mkdir(parents=True, exist_ok=False)
        target = target_directory / source.name
        try:
            with source.open("rb") as input_stream, target.open("xb") as output_stream:
                shutil.copyfileobj(input_stream, output_stream)
                output_stream.flush()
                os.fsync(output_stream.fileno())
        except Exception:
            target.unlink(missing_ok=True)
            raise
        _sync_directory(target_directory)
        return target

    def _preserve_metadata_document(
        self, execution_id: str, document: Mapping[str, object]
    ) -> Path:
        target_directory = self._execution_directory(execution_id) / "metadata"
        target_directory.mkdir(parents=True, exist_ok=False)
        target = target_directory / "source.json"
        try:
            with target.open("x", encoding="utf-8", newline="\n") as output_stream:
                json.dump(document, output_stream, ensure_ascii=False, sort_keys=True)
                output_stream.write("\n")
                output_stream.flush()
                os.fsync(output_stream.fileno())
        except Exception:
            target.unlink(missing_ok=True)
            raise
        _sync_directory(target_directory)
        return target

    @staticmethod
    def _read_metadata_document(source: Path) -> Mapping[str, object]:
        document = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise _InvalidMetadataTopLevel
        return document

    def _execution_directory(self, execution_id: str) -> Path:
        encoded = urlsafe_b64encode(execution_id.encode("utf-8")).decode("ascii")
        return self._storage_root / "processing-evidence" / f"id-{encoded}"

    def _evidence_path(self, execution_id: str) -> Path:
        return self._execution_directory(execution_id) / "evidence.json"

    def _write_new_evidence(self, evidence: ReportingProcessingEvidence) -> None:
        _write_json(self._evidence_path(evidence.execution_id), asdict(evidence), replace=False)

    def _write_evidence(self, evidence: ReportingProcessingEvidence) -> None:
        _write_json(self._evidence_path(evidence.execution_id), asdict(evidence), replace=True)

    def _read_evidence(self, execution_id: str) -> ReportingProcessingEvidence:
        try:
            document = json.loads(self._evidence_path(execution_id).read_text(encoding="utf-8"))
            evidence = _evidence_from_document(document)
        except FileNotFoundError as error:
            raise _ProcessingEvidenceNotFoundError from error
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            raise CorruptProcessingEvidenceError(
                "Processing evidence cannot be safely reopened."
            ) from error
        if evidence.execution_id != execution_id:
            raise CorruptProcessingEvidenceError(
                "Processing evidence identity does not match its execution."
            )
        return evidence

    def _reference(self, path: Path) -> str:
        return path.relative_to(self._storage_root).as_posix()

    def _resolve_execution_reference(
        self, execution_id: str, reference: str, artifact: str
    ) -> Path:
        relative = Path(reference)
        if relative.is_absolute() or ".." in relative.parts:
            raise CorruptProcessingEvidenceError(
                "Processing evidence reference escapes its execution namespace."
            )
        candidate = (self._storage_root / relative).resolve()
        execution_directory = self._resolved_execution_namespace(execution_id)
        if artifact == "result":
            expected = execution_directory / "structured-result.json"
            valid = candidate == expected
        else:
            expected_parent = execution_directory / artifact
            valid = candidate.parent == expected_parent and bool(candidate.name)
        if not valid:
            raise CorruptProcessingEvidenceError(
                "Processing evidence reference escapes its execution namespace."
            )
        return candidate

    def _resolved_execution_namespace(self, execution_id: str) -> Path:
        resolved_storage_root = self._storage_root.resolve()
        resolved_processing_root = (self._storage_root / "processing-evidence").resolve()
        execution_directory = self._execution_directory(execution_id)
        resolved_execution_directory = execution_directory.resolve()
        expected_execution_directory = resolved_processing_root / execution_directory.name
        if (
            not resolved_processing_root.is_relative_to(resolved_storage_root)
            or not resolved_execution_directory.is_relative_to(resolved_storage_root)
            or resolved_execution_directory != expected_execution_directory
        ):
            raise CorruptProcessingEvidenceError(
                "Processing evidence execution namespace escapes authoritative storage."
            )
        return resolved_execution_directory

    @staticmethod
    def _verify_preserved_file(path: Path, evidence: PreservedFileEvidence) -> None:
        try:
            actual_hash = _sha256(path)
        except OSError as error:
            raise CorruptProcessingEvidenceError(
                "A referenced historical source cannot be read."
            ) from error
        if actual_hash != evidence.sha256:
            raise CorruptProcessingEvidenceError(
                "A referenced historical source does not match its SHA-256."
            )


class _InvalidMetadataTopLevel(Exception):
    pass


class _HashingFailure(Exception):
    pass


class _MetadataPreservationFailure(Exception):
    pass


def _validate_effective_metadata(metadata: object) -> None:
    if not isinstance(metadata, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()
    ):
        raise TypeError("effective metadata must be a string mapping")


def _identity_map(execution: ReportingExecution) -> dict[str, str]:
    identities = {item.name: item.value for item in execution.supplied_identities}
    if len(identities) != len(execution.supplied_identities):
        raise CorruptProcessingEvidenceError(
            "Execution contains duplicate component identity names."
        )
    return identities


def _component_identity_fingerprint(identities: Mapping[str, str]) -> str:
    relevant = {
        name: identities[name]
        for name in (
            "metadata_transformation",
            "processing_implementation",
            "structured_result_contract",
        )
    }
    serialized = json.dumps(
        relevant, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _evidence_from_document(document: object) -> ReportingProcessingEvidence:
    if not isinstance(document, dict):
        raise TypeError("processing evidence must be an object")
    expected_fields = {
        "contract_identity",
        "execution_id",
        "metadata_was_supplied",
        "workbook",
        "metadata_source",
        "effective_metadata",
        "structured_result_reference",
        "input_contract_evaluation_performed",
        "business_approval_asserted",
        "component_identities_sha256",
    }
    if set(document) != expected_fields:
        raise ValueError("processing evidence fields do not match its contract")
    if document["contract_identity"] != REPORTING_PROCESSING_EVIDENCE_CONTRACT_ID:
        raise ValueError("unsupported processing evidence contract")
    effective = document["effective_metadata"]
    if effective is not None:
        _validate_effective_metadata(effective)
    return ReportingProcessingEvidence(
        contract_identity=document["contract_identity"],
        execution_id=_required_string(document["execution_id"]),
        metadata_was_supplied=_required_bool(document["metadata_was_supplied"]),
        workbook=_preserved_file_from_document(document["workbook"]),
        metadata_source=_preserved_file_from_document(document["metadata_source"]),
        effective_metadata=None if effective is None else dict(effective),
        structured_result_reference=_optional_string(document["structured_result_reference"]),
        input_contract_evaluation_performed=_required_bool(
            document["input_contract_evaluation_performed"]
        ),
        business_approval_asserted=_required_bool(document["business_approval_asserted"]),
        component_identities_sha256=_required_string(document["component_identities_sha256"]),
    )


def _preserved_file_from_document(document: object) -> PreservedFileEvidence | None:
    if document is None:
        return None
    if not isinstance(document, dict):
        raise TypeError("preserved file evidence must be an object")
    if set(document) != {"reference", "sha256"}:
        raise ValueError("preserved file evidence fields do not match its contract")
    return PreservedFileEvidence(
        reference=_required_string(document["reference"]),
        sha256=_required_string(document["sha256"]),
    )


def _required_string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError("value must be a non-blank string")
    return value


def _optional_string(value: object) -> str | None:
    return None if value is None else _required_string(value)


def _required_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("value must be a boolean")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, document: Mapping[str, object], *, replace: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary_path, path)
        else:
            os.link(temporary_path, path)
        _sync_directory(path.parent)
    finally:
        temporary_path.unlink(missing_ok=True)


def _sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
