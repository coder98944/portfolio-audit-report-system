"""Traceable V4 publication of one required registered HTML artifact."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path

from audit_system.completed_audit_html import (
    TECHNICAL_RENDERER_ID,
    render_completed_audit_html,
)
from audit_system.completed_audit_report import (
    PENDING_METADATA,
    AggregateOutcomeMetrics,
    AuditOutcomeMetrics,
    AvailabilityMetrics,
    CompletedAuditReportData,
    CurrentAuditMetrics,
    ObservationDistributionItem,
    ObservationSummary,
    ReportSource,
    ReportWarning,
    SectionMetrics,
    StoredMetricComparison,
    WarningCount,
)
from audit_system.executive_report_html import (
    EXECUTIVE_RENDERER_ID,
    render_executive_report_html_from_effective_metadata,
)
from audit_system.operator_generation import processing_metadata_from_facts
from audit_system.reporting_execution import (
    ExecutionOutcome,
    ReportingExecution,
    ReportingExecutionRegistry,
    ReportingExecutionSummary,
)
from audit_system.reporting_processing import (
    METADATA_STAGE,
    PROCESSING_IMPLEMENTATION_ID,
    RESULT_STAGE,
    WORKBOOK_STAGE,
    ReopenedReportingProcessing,
    ReportingProcessingError,
    ReportingProcessingPipeline,
)
from audit_system.structured_audit_result import (
    AggregateMetricsSnapshot,
    DurableCompletedAuditResult,
    OutcomeMetricsSnapshot,
)

REPORTING_PUBLICATION_EVIDENCE_CONTRACT_ID = "audit-report.reporting-publication.evidence/4"
RENDERING_STAGE = "rendering"
ARTIFACT_PUBLICATION_STAGE = "artifact_publication"

_PLACEHOLDER_IDENTITIES = {"unknown", "current", "default"}
_SUPPORTED_VARIANTS = frozenset({"technical", "executive"})
_TECHNICAL_OPERATOR_METADATA = frozenset(
    {
        "tienda",
        "fecha de asignacion",
        "auditor responsable",
        "elaborado por",
        "producto",
        "reporting readiness declared",
        "cliente",
        "fecha de eventos",
        "hora inicio de eventos",
        "hora fin de eventos",
        "timezone de eventos",
        "motivo",
        "alcance informado",
    }
)
_PRESERVATION_PROVENANCE = ("Archivo fuente leído sin modificaciones y referenciado por SHA-256.",)
_DEFAULT_PROCESSING_PROVENANCE = (
    "Hojas y zonas sustituidas por identificadores anónimos en el ReportData.",
    "Métricas globales calculadas como agregado físico de filas auditadas detectadas.",
)


class ReportingPublicationError(Exception):
    """Base error for V4 publication and artifact evidence."""


class PublicationPreconditionError(ReportingPublicationError):
    """Raised when an execution or durable V4 record is incompatible."""


class OutcomeRegistrationError(ReportingPublicationError):
    """Raised when V1 could not record success after publication completed."""


class ArtifactNotAvailableError(ReportingPublicationError):
    """Raised when registered artifact bytes are not currently available and integral."""


class ArtifactCurrentState(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_INTEGRAL = "not_integral"


@dataclass(frozen=True, slots=True)
class RendererComponent:
    identity: str
    render: Callable[[CompletedAuditReportData, Mapping[str, str]], str]

    def __post_init__(self) -> None:
        if not isinstance(self.identity, str) or not self.identity.strip():
            raise ValueError("A renderer component requires an explicit identity.")
        if self.identity.strip().casefold() in _PLACEHOLDER_IDENTITIES:
            raise ValueError("A renderer component cannot use a placeholder identity.")
        if not callable(self.render):
            raise TypeError("A renderer component requires callable behavior.")


@dataclass(frozen=True, slots=True)
class PublishedArtifactEvidence:
    artifact_type: str
    reference: str
    sha256: str
    publication_registered: bool


@dataclass(frozen=True, slots=True)
class ReportingPublicationEvidence:
    contract_identity: str
    execution_id: str
    variant: str
    renderer_identity: str
    candidate_sha256: str | None
    artifact: PublishedArtifactEvidence | None


@dataclass(frozen=True, slots=True)
class RegisteredHtmlArtifact:
    execution_id: str
    artifact_type: str
    variant: str
    renderer_identity: str
    reference: str
    sha256: str


@dataclass(frozen=True, slots=True)
class AvailableArtifactBytes:
    """Verified registered bytes without exposing their storage location."""

    content: bytes
    artifact_type: str
    variant: str


@dataclass(frozen=True, slots=True)
class ReopenedReportingPublication:
    processing: ReopenedReportingProcessing
    evidence: ReportingPublicationEvidence | None
    artifact: RegisteredHtmlArtifact | None
    artifact_path: Path | None
    current_state: ArtifactCurrentState | None


def _technical_renderer(report: CompletedAuditReportData, metadata: Mapping[str, str]) -> str:
    return render_completed_audit_html(report, metadata)


def _executive_renderer(report: CompletedAuditReportData, metadata: Mapping[str, str]) -> str:
    return render_executive_report_html_from_effective_metadata(report, metadata)


def _renderer_metadata(
    execution: ReportingExecution,
    processing: ReopenedReportingProcessing,
) -> dict[str, str]:
    effective = dict(processing.evidence.effective_metadata or {})
    if execution.requested_variant == "executive":
        return effective
    if execution.operator_request is None:
        return {}
    declared = processing_metadata_from_facts(execution.operator_request)
    return {key: value for key, value in declared.items() if key in _TECHNICAL_OPERATOR_METADATA}


class ReportingPublicationPipeline:
    """Internal V4 orchestrator over registered V1, V2, and V3 history."""

    def __init__(
        self,
        *,
        storage_root: Path,
        renderers: Mapping[str, RendererComponent] | None = None,
        candidate_stager: Callable[[bytes, Path], Path] | None = None,
        artifact_hasher: Callable[[Path], str] | None = None,
        artifact_publisher: Callable[[Path, Path], None] | None = None,
    ) -> None:
        self._storage_root = storage_root
        self._registry = ReportingExecutionRegistry(archive_root=storage_root)
        self._processing = ReportingProcessingPipeline(storage_root=storage_root)
        self._renderers = dict(
            renderers
            or {
                "technical": RendererComponent(TECHNICAL_RENDERER_ID, _technical_renderer),
                "executive": RendererComponent(EXECUTIVE_RENDERER_ID, _executive_renderer),
            }
        )
        if any(
            not isinstance(component, RendererComponent) for component in self._renderers.values()
        ):
            raise TypeError("Every replaceable renderer must be a RendererComponent.")
        self._candidate_stager = candidate_stager or _stage_candidate
        self._artifact_hasher = artifact_hasher or _sha256
        self._artifact_publisher = artifact_publisher or _publish_without_overwrite

    def publish(self, execution_id: str) -> ReopenedReportingPublication:
        execution = self._registry.get_execution(execution_id)
        if execution.requested_variant not in _SUPPORTED_VARIANTS:
            raise PublicationPreconditionError(
                "V4 only supports the technical and executive requested variants."
            )
        if execution.outcome is not None:
            raise PublicationPreconditionError("A terminal execution cannot enter V4.")
        try:
            processing = self._processing.reopen_for_extension(
                execution_id,
                allowed_extension_stages=frozenset({RENDERING_STAGE, ARTIFACT_PUBLICATION_STAGE}),
            )
        except ReportingProcessingError as error:
            raise PublicationPreconditionError(
                "V4 requires a registered structured result from V3."
            ) from error
        self._require_v3_precondition(processing)
        renderer = self._renderers.get(execution.requested_variant)
        if renderer is None:
            self._registry.record_stage_attempt(execution_id, RENDERING_STAGE)
            return self._capture_failure(
                execution_id,
                RENDERING_STAGE,
                "RENDERER_UNSUPPORTED",
                "La variante solicitada no tiene un renderer soportado.",
                "No existe un componente identificado para la variante solicitada.",
            )

        self._registry.record_supplied_identity(
            execution_id,
            "renderer_implementation",
            renderer.identity,
        )
        try:
            self._registry.record_stage_attempt(execution_id, RENDERING_STAGE)
        except Exception:
            return self._capture_failure(
                execution_id,
                RENDERING_STAGE,
                "LIFECYCLE_REGISTRATION_FAILURE",
                "No fue posible registrar el inicio del rendering.",
                "V1 no pudo documentar la etapa intentada antes de ejecutar el renderer.",
            )
        evidence = ReportingPublicationEvidence(
            contract_identity=REPORTING_PUBLICATION_EVIDENCE_CONTRACT_ID,
            execution_id=execution_id,
            variant=execution.requested_variant,
            renderer_identity=renderer.identity,
            candidate_sha256=None,
            artifact=None,
        )
        try:
            self._write_new_evidence(evidence)
        except OSError:
            if self._evidence_is_visible(evidence):
                return self._capture_failure(
                    execution_id,
                    RENDERING_STAGE,
                    "PUBLICATION_EVIDENCE_INITIALIZATION_DURABILITY_FAILURE",
                    "La evidencia inicial quedó visible sin confirmación de durabilidad.",
                    "El sidecar V4 coincide, pero su sincronización durable no fue confirmada.",
                )
            return self._capture_failure(
                execution_id,
                RENDERING_STAGE,
                "PUBLICATION_EVIDENCE_INITIALIZATION_FAILURE",
                "No fue posible iniciar la evidencia durable de publicación.",
                "El sidecar V4 inicial no pudo registrarse.",
            )

        projection = _safe_report_projection(
            processing.structured_result,
            provenance=_safe_provenance(processing.execution),
        )
        effective_metadata = _renderer_metadata(execution, processing)
        try:
            candidate_html = renderer.render(projection, effective_metadata)
            if not isinstance(candidate_html, str):
                raise TypeError("renderer output must be text")
            candidate_bytes = candidate_html.encode("utf-8")
        except Exception:
            return self._capture_failure(
                execution_id,
                RENDERING_STAGE,
                "RENDERER_FAILURE",
                "No fue posible producir el HTML solicitado.",
                "El renderer identificado no produjo bytes HTML completos.",
            )
        evidence = replace(evidence, candidate_sha256=_sha256_bytes(candidate_bytes))
        try:
            self._write_evidence(evidence)
        except OSError:
            if self._evidence_is_visible(evidence):
                return self._capture_failure(
                    execution_id,
                    RENDERING_STAGE,
                    "PUBLICATION_EVIDENCE_DURABILITY_FAILURE",
                    "La evidencia del candidato quedó visible sin durabilidad confirmada.",
                    "El sidecar coincide con el candidato, pero falló su sincronización durable.",
                )
            return self._capture_failure(
                execution_id,
                RENDERING_STAGE,
                "PUBLICATION_EVIDENCE_REGISTRATION_FAILURE",
                "No fue posible registrar la evidencia del rendering.",
                "El sidecar V4 no pudo registrar el candidato ya producido.",
            )
        checkpoint_failure = self._record_checkpoint(execution_id, RENDERING_STAGE)
        if checkpoint_failure is not None:
            return checkpoint_failure

        self._registry.record_stage_attempt(execution_id, ARTIFACT_PUBLICATION_STAGE)
        namespace = self._processing_namespace(execution_id)
        staged_path: Path | None = None
        try:
            try:
                artifact_namespace = self._artifact_namespace(execution_id)
            except PublicationPreconditionError as error:
                raise _ArtifactPublicationFailure from error
            try:
                staged_path = self._candidate_stager(candidate_bytes, namespace)
            except Exception as error:
                raise _ArtifactStagingFailure from error
            try:
                artifact_hash = self._artifact_hasher(staged_path)
            except Exception as error:
                raise _ArtifactHashingFailure from error
            if artifact_hash != evidence.candidate_sha256:
                raise _ArtifactHashingFailure
            destination = artifact_namespace / f"{execution.requested_variant}.html"
            try:
                self._artifact_publisher(staged_path, destination)
            except FileExistsError as error:
                raise _ArtifactCollision from error
            except Exception as error:
                raise _ArtifactPublicationFailure from error
            try:
                destination = self._revalidate_published_artifact(
                    execution_id,
                    execution.requested_variant,
                    destination,
                )
            except PublicationPreconditionError as error:
                raise _ArtifactPublicationFailure from error
            try:
                published_hash = self._artifact_hasher(destination)
            except Exception as error:
                raise _ArtifactHashingFailure from error
            if published_hash != artifact_hash:
                raise _ArtifactHashingFailure
            artifact_hash = published_hash
        except _ArtifactStagingFailure:
            return self._capture_failure(
                execution_id,
                ARTIFACT_PUBLICATION_STAGE,
                "ARTIFACT_STAGING_FAILURE",
                "No fue posible estabilizar el HTML candidato.",
                "La escritura temporal del artefacto no pudo completarse.",
            )
        except _ArtifactHashingFailure:
            return self._capture_failure(
                execution_id,
                ARTIFACT_PUBLICATION_STAGE,
                "ARTIFACT_HASHING_FAILURE",
                "No fue posible calcular el hash del HTML candidato.",
                "La verificación SHA-256 del archivo estabilizado falló.",
            )
        except _ArtifactCollision:
            return self._capture_failure(
                execution_id,
                ARTIFACT_PUBLICATION_STAGE,
                "ARTIFACT_PUBLICATION_COLLISION",
                "La publicación no puede sobrescribir un artefacto existente.",
                "El destino histórico requerido ya estaba ocupado.",
            )
        except _ArtifactPublicationFailure:
            return self._capture_failure(
                execution_id,
                ARTIFACT_PUBLICATION_STAGE,
                "ARTIFACT_PUBLICATION_FAILURE",
                "No fue posible publicar el artefacto HTML.",
                "La publicación local sin sobrescritura no pudo completarse.",
            )
        finally:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)

        artifact_evidence = PublishedArtifactEvidence(
            artifact_type="html",
            reference=self._reference(destination),
            sha256=artifact_hash,
            publication_registered=True,
        )
        evidence = replace(evidence, artifact=artifact_evidence)
        try:
            self._write_evidence(evidence)
        except OSError:
            if self._evidence_is_visible(evidence):
                return self._capture_failure(
                    execution_id,
                    ARTIFACT_PUBLICATION_STAGE,
                    "ARTIFACT_REGISTRATION_DURABILITY_FAILURE",
                    "El registro del artefacto quedó visible sin durabilidad confirmada.",
                    "El sidecar coincide con el artefacto, pero falló su sincronización durable.",
                )
            return self._capture_failure(
                execution_id,
                ARTIFACT_PUBLICATION_STAGE,
                "ARTIFACT_REGISTRATION_FAILURE",
                "El HTML fue publicado, pero no pudo registrarse como artefacto.",
                "El archivo final queda como residuo físico no autoritativo.",
            )
        checkpoint_failure = self._record_checkpoint(execution_id, ARTIFACT_PUBLICATION_STAGE)
        if checkpoint_failure is not None:
            return checkpoint_failure
        try:
            self._verify_success_readiness(execution_id, evidence)
        except Exception as error:
            raise OutcomeRegistrationError(
                "The registered artifact could not be verified before success."
            ) from error
        try:
            self._registry.record_success(execution_id)
        except Exception as error:
            if self._registry.get_execution(execution_id).outcome is ExecutionOutcome.SUCCESS:
                return self.reopen(execution_id)
            raise OutcomeRegistrationError(
                "The artifact was registered, but V1 could not record success."
            ) from error
        return self.reopen(execution_id)

    def reopen(self, execution_id: str) -> ReopenedReportingPublication:
        try:
            processing = self._processing.reopen_for_extension(
                execution_id,
                allowed_extension_stages=frozenset({RENDERING_STAGE, ARTIFACT_PUBLICATION_STAGE}),
            )
        except ReportingProcessingError as error:
            raise PublicationPreconditionError(
                "V4 cannot reopen contradictory V1/V3 processing history."
            ) from error
        execution = processing.execution
        checkpoints = tuple(item.stage for item in execution.checkpoints)
        expected_prefix = (
            WORKBOOK_STAGE,
            METADATA_STAGE,
            RESULT_STAGE,
            RENDERING_STAGE,
            ARTIFACT_PUBLICATION_STAGE,
        )
        if checkpoints != expected_prefix[: len(checkpoints)]:
            raise PublicationPreconditionError(
                "Execution checkpoints contradict the V4 publication order."
            )
        try:
            evidence = self._read_evidence(execution_id)
        except _PublicationEvidenceNotFound:
            if self._allows_absent_evidence(execution):
                return ReopenedReportingPublication(processing, None, None, None, None)
            raise PublicationPreconditionError(
                "Publication evidence required by this execution is missing."
            ) from None
        self._validate_evidence(execution, evidence)
        if evidence.artifact is None:
            return ReopenedReportingPublication(processing, evidence, None, None, None)
        artifact = RegisteredHtmlArtifact(
            execution_id=execution_id,
            artifact_type=evidence.artifact.artifact_type,
            variant=evidence.variant,
            renderer_identity=evidence.renderer_identity,
            reference=evidence.artifact.reference,
            sha256=evidence.artifact.sha256,
        )
        path = self._resolve_artifact_reference(execution_id, artifact)
        try:
            actual_hash = self._artifact_hasher(path)
        except (FileNotFoundError, PermissionError, OSError):
            state = ArtifactCurrentState.UNAVAILABLE
        else:
            state = (
                ArtifactCurrentState.AVAILABLE
                if actual_hash == artifact.sha256
                else ArtifactCurrentState.NOT_INTEGRAL
            )
        return ReopenedReportingPublication(processing, evidence, artifact, path, state)

    def read_available_artifact(self, execution_id: str) -> AvailableArtifactBytes:
        """Return exact registered bytes only while the V4 artifact remains integral."""

        reopened = self.reopen(execution_id)
        if (
            reopened.current_state is not ArtifactCurrentState.AVAILABLE
            or reopened.artifact is None
        ):
            raise ArtifactNotAvailableError(
                "The registered artifact is not currently available and integral."
            )
        path = self._resolve_artifact_reference(execution_id, reopened.artifact)
        try:
            content = path.read_bytes()
        except OSError as error:
            raise ArtifactNotAvailableError(
                "The registered artifact is not currently available and integral."
            ) from error
        if _sha256_bytes(content) != reopened.artifact.sha256:
            raise ArtifactNotAvailableError(
                "The registered artifact is not currently available and integral."
            )
        return AvailableArtifactBytes(
            content=content,
            artifact_type=reopened.artifact.artifact_type,
            variant=reopened.artifact.variant,
        )

    def list_executions(self) -> tuple[ReportingExecutionSummary, ...]:
        return self._registry.list_executions()

    @staticmethod
    def _require_v3_precondition(processing: ReopenedReportingProcessing) -> None:
        if processing.structured_result is None:
            raise PublicationPreconditionError(
                "V4 requires a registered structured result from V3."
            )
        expected = (WORKBOOK_STAGE, METADATA_STAGE, RESULT_STAGE)
        checkpoints = tuple(item.stage for item in processing.execution.checkpoints)
        if checkpoints != expected:
            raise PublicationPreconditionError(
                "V4 can only begin immediately after the complete V3 boundary."
            )
        if processing.execution.outcome is not None:
            raise PublicationPreconditionError("A terminal execution cannot enter V4.")
        if (
            processing.execution.last_attempted_stage is None
            or processing.execution.last_attempted_stage.stage != RESULT_STAGE
        ):
            raise PublicationPreconditionError(
                "V4 can only begin from the completed V3 result boundary."
            )

    def _record_checkpoint(
        self, execution_id: str, stage: str
    ) -> ReopenedReportingPublication | None:
        try:
            self._registry.record_checkpoint(execution_id, stage)
        except Exception:
            return self._capture_failure(
                execution_id,
                stage,
                "LIFECYCLE_REGISTRATION_FAILURE",
                "La evidencia fue producida, pero no pudo registrarse su checkpoint.",
                "V1 no pudo documentar la frontera V4 completada.",
            )
        return None

    def _capture_failure(
        self,
        execution_id: str,
        stage: str,
        category: str,
        safe_message: str,
        controlled_diagnostic: str,
    ) -> ReopenedReportingPublication:
        self._registry.record_failure(
            execution_id,
            stage=stage,
            category=category,
            safe_message=safe_message,
            controlled_diagnostic=controlled_diagnostic,
        )
        return self.reopen(execution_id)

    @staticmethod
    def _allows_absent_evidence(execution: ReportingExecution) -> bool:
        v4_checkpoints = {
            item.stage
            for item in execution.checkpoints
            if item.stage in {RENDERING_STAGE, ARTIFACT_PUBLICATION_STAGE}
        }
        if v4_checkpoints:
            return False
        if (
            execution.last_attempted_stage is not None
            and execution.last_attempted_stage.stage == RESULT_STAGE
            and execution.outcome is None
        ):
            return True
        return (
            execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
            and execution.failure is not None
            and execution.failure.stage == RENDERING_STAGE
            and (
                execution.failure.category
                in {
                    "RENDERER_UNSUPPORTED",
                    "PUBLICATION_EVIDENCE_INITIALIZATION_FAILURE",
                }
                or (
                    execution.failure.category == "LIFECYCLE_REGISTRATION_FAILURE"
                    and execution.last_attempted_stage is not None
                    and execution.last_attempted_stage.stage in {RESULT_STAGE, RENDERING_STAGE}
                    and "renderer_implementation"
                    in {item.name for item in execution.supplied_identities}
                )
            )
        )

    @staticmethod
    def _validate_evidence(
        execution: ReportingExecution, evidence: ReportingPublicationEvidence
    ) -> None:
        if evidence.execution_id != execution.execution_id:
            raise PublicationPreconditionError(
                "Publication evidence identity contradicts its execution."
            )
        if evidence.variant != execution.requested_variant:
            raise PublicationPreconditionError(
                "Publication evidence variant contradicts its execution."
            )
        identities = {item.name: item.value for item in execution.supplied_identities}
        if identities.get("renderer_implementation") != evidence.renderer_identity:
            raise PublicationPreconditionError(
                "Renderer identity contradicts the V1 execution identity."
            )
        if evidence.renderer_identity.strip().casefold() in _PLACEHOLDER_IDENTITIES:
            raise PublicationPreconditionError(
                "Publication evidence contains a placeholder renderer identity."
            )
        checkpoints = {item.stage for item in execution.checkpoints}
        if RENDERING_STAGE in checkpoints and evidence.candidate_sha256 is None:
            raise PublicationPreconditionError(
                "Rendering checkpoint has no durable candidate evidence."
            )
        if evidence.artifact is not None:
            if evidence.artifact.artifact_type != "html":
                raise PublicationPreconditionError(
                    "Publication evidence contains an unsupported artifact type."
                )
            if (
                evidence.candidate_sha256 is None
                or evidence.artifact.sha256 != evidence.candidate_sha256
            ):
                raise PublicationPreconditionError(
                    "Registered artifact contradicts its rendered candidate."
                )
            if RENDERING_STAGE not in checkpoints:
                raise PublicationPreconditionError(
                    "Registered artifact precedes the rendering checkpoint."
                )
            if not evidence.artifact.publication_registered:
                raise PublicationPreconditionError(
                    "Artifact evidence does not assert authoritative registration."
                )
        if ARTIFACT_PUBLICATION_STAGE in checkpoints and evidence.artifact is None:
            raise PublicationPreconditionError("Publication checkpoint has no registered artifact.")
        if execution.outcome is ExecutionOutcome.SUCCESS and (
            ARTIFACT_PUBLICATION_STAGE not in checkpoints or evidence.artifact is None
        ):
            raise PublicationPreconditionError(
                "Successful outcome precedes required artifact registration."
            )
        if (
            ARTIFACT_PUBLICATION_STAGE in checkpoints
            and execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
        ):
            raise PublicationPreconditionError(
                "A captured failure cannot follow the completed publication checkpoint."
            )
        if evidence.artifact is not None and ARTIFACT_PUBLICATION_STAGE not in checkpoints:
            if (
                execution.last_attempted_stage is None
                or execution.last_attempted_stage.stage != ARTIFACT_PUBLICATION_STAGE
                or execution.failure is None
                or execution.failure.category
                not in {
                    "ARTIFACT_REGISTRATION_FAILURE",
                    "ARTIFACT_REGISTRATION_DURABILITY_FAILURE",
                    "LIFECYCLE_REGISTRATION_FAILURE",
                }
            ):
                raise PublicationPreconditionError(
                    "Partial registered artifact contradicts V1 lifecycle evidence."
                )
        attempted_stage = (
            execution.last_attempted_stage.stage
            if execution.last_attempted_stage is not None
            else None
        )
        if execution.failure is not None and execution.failure.stage != attempted_stage:
            raise PublicationPreconditionError(
                "V4 failure stage contradicts the last attempted stage."
            )
        if evidence.candidate_sha256 is None:
            if attempted_stage != RENDERING_STAGE or RENDERING_STAGE in checkpoints:
                raise PublicationPreconditionError(
                    "Missing candidate evidence contradicts V4 lifecycle progress."
                )
            allowed_failures = {
                "RENDERER_FAILURE",
                "PUBLICATION_EVIDENCE_REGISTRATION_FAILURE",
                "PUBLICATION_EVIDENCE_INITIALIZATION_DURABILITY_FAILURE",
            }
        elif RENDERING_STAGE not in checkpoints:
            if attempted_stage != RENDERING_STAGE:
                raise PublicationPreconditionError(
                    "Candidate evidence precedes its rendering attempt."
                )
            allowed_failures = {
                "PUBLICATION_EVIDENCE_REGISTRATION_FAILURE",
                "PUBLICATION_EVIDENCE_DURABILITY_FAILURE",
                "LIFECYCLE_REGISTRATION_FAILURE",
            }
        elif evidence.artifact is None:
            if attempted_stage not in {RENDERING_STAGE, ARTIFACT_PUBLICATION_STAGE}:
                raise PublicationPreconditionError(
                    "Artifact absence contradicts V4 lifecycle progress."
                )
            allowed_failures = {
                "ARTIFACT_STAGING_FAILURE",
                "ARTIFACT_HASHING_FAILURE",
                "ARTIFACT_PUBLICATION_COLLISION",
                "ARTIFACT_PUBLICATION_FAILURE",
                "ARTIFACT_REGISTRATION_FAILURE",
                "ARTIFACT_REGISTRATION_DURABILITY_FAILURE",
            }
        else:
            if attempted_stage != ARTIFACT_PUBLICATION_STAGE:
                raise PublicationPreconditionError(
                    "Registered artifact contradicts the attempted V4 stage."
                )
            allowed_failures = {
                "ARTIFACT_REGISTRATION_FAILURE",
                "ARTIFACT_REGISTRATION_DURABILITY_FAILURE",
                "LIFECYCLE_REGISTRATION_FAILURE",
            }
        if execution.failure is not None and execution.failure.category not in allowed_failures:
            raise PublicationPreconditionError(
                "Captured failure contradicts durable V4 publication evidence."
            )
        if evidence.candidate_sha256 is not None:
            _require_sha256(evidence.candidate_sha256)
        if evidence.artifact is not None:
            _require_sha256(evidence.artifact.sha256)

    def _processing_namespace(self, execution_id: str) -> Path:
        return self._processing._resolved_execution_namespace(execution_id)

    def _artifact_namespace(self, execution_id: str) -> Path:
        resolved_storage = self._storage_root.resolve()
        reports_root = self._storage_root / "reports"
        resolved_reports = reports_root.resolve()
        expected_reports = resolved_storage / "reports"
        if resolved_reports != expected_reports:
            raise PublicationPreconditionError(
                "Artifact namespace escapes the authoritative storage root."
            )
        execution_name = self._processing_namespace(execution_id).name
        namespace = reports_root / execution_name
        resolved_namespace = namespace.resolve()
        expected_namespace = resolved_reports / execution_name
        if resolved_namespace != expected_namespace:
            raise PublicationPreconditionError(
                "Artifact namespace escapes its execution namespace."
            )
        return resolved_namespace

    def _evidence_path(self, execution_id: str) -> Path:
        namespace = self._processing_namespace(execution_id)
        path = namespace / "publication.json"
        if path.resolve() != path:
            raise PublicationPreconditionError(
                "Publication evidence escapes its execution namespace."
            )
        return path

    def _write_new_evidence(self, evidence: ReportingPublicationEvidence) -> None:
        _write_json(self._evidence_path(evidence.execution_id), asdict(evidence), replace=False)

    def _write_evidence(self, evidence: ReportingPublicationEvidence) -> None:
        _write_json(self._evidence_path(evidence.execution_id), asdict(evidence), replace=True)

    def _read_evidence(self, execution_id: str) -> ReportingPublicationEvidence:
        try:
            document = json.loads(self._evidence_path(execution_id).read_text(encoding="utf-8"))
            return _evidence_from_document(document)
        except FileNotFoundError as error:
            raise _PublicationEvidenceNotFound from error
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as error:
            raise PublicationPreconditionError(
                "Publication evidence cannot be safely reopened."
            ) from error

    def _evidence_is_visible(self, expected: ReportingPublicationEvidence) -> bool:
        try:
            return self._read_evidence(expected.execution_id) == expected
        except (ReportingPublicationError, _PublicationEvidenceNotFound):
            return False

    def _reference(self, path: Path) -> str:
        return path.relative_to(self._storage_root.resolve()).as_posix()

    def _resolve_artifact_reference(
        self, execution_id: str, artifact: RegisteredHtmlArtifact
    ) -> Path:
        relative = Path(artifact.reference)
        if relative.is_absolute() or ".." in relative.parts:
            raise PublicationPreconditionError(
                "Artifact reference escapes its execution namespace."
            )
        namespace = self._artifact_namespace(execution_id)
        candidate = (self._storage_root / relative).resolve()
        expected = namespace / f"{artifact.variant}.html"
        if candidate != expected:
            raise PublicationPreconditionError(
                "Artifact reference escapes its execution namespace."
            )
        return candidate

    def _revalidate_published_artifact(
        self, execution_id: str, variant: str, destination: Path
    ) -> Path:
        namespace = self._artifact_namespace(execution_id)
        expected = namespace / f"{variant}.html"
        if destination.resolve() != expected:
            raise PublicationPreconditionError(
                "Published artifact escapes its execution namespace."
            )
        return expected

    def _verify_success_readiness(
        self, execution_id: str, expected: ReportingPublicationEvidence
    ) -> None:
        visible = self._read_evidence(execution_id)
        if visible != expected or visible.artifact is None:
            raise PublicationPreconditionError(
                "Registered artifact evidence changed before success."
            )
        execution = self._registry.get_execution(execution_id)
        self._validate_evidence(execution, visible)
        artifact = RegisteredHtmlArtifact(
            execution_id=execution_id,
            artifact_type=visible.artifact.artifact_type,
            variant=visible.variant,
            renderer_identity=visible.renderer_identity,
            reference=visible.artifact.reference,
            sha256=visible.artifact.sha256,
        )
        path = self._resolve_artifact_reference(execution_id, artifact)
        if not path.is_file():
            raise PublicationPreconditionError(
                "Registered artifact is not available before success."
            )


class _PublicationEvidenceNotFound(Exception):
    pass


class _ArtifactStagingFailure(Exception):
    pass


class _ArtifactHashingFailure(Exception):
    pass


class _ArtifactCollision(Exception):
    pass


class _ArtifactPublicationFailure(Exception):
    pass


def _safe_provenance(execution: ReportingExecution) -> tuple[str, ...]:
    identities = {item.name: item.value for item in execution.supplied_identities}
    if identities.get("processing_implementation") == PROCESSING_IMPLEMENTATION_ID:
        return _PRESERVATION_PROVENANCE + _DEFAULT_PROCESSING_PROVENANCE
    return _PRESERVATION_PROVENANCE


def _safe_report_projection(
    result: DurableCompletedAuditResult, *, provenance: tuple[str, ...]
) -> CompletedAuditReportData:
    snapshot = result.snapshot
    current = snapshot.current_audit
    return CompletedAuditReportData(
        source=ReportSource(
            filename="",
            sha256=result.provenance.source_sha256,
            extracted_at=result.provenance.extracted_at,
        ),
        current_audit=CurrentAuditMetrics(
            reviewed_rows=current.reviewed_rows,
            section_count=len(current.sections),
            global_metrics=_aggregate_projection(current.global_metrics),
            section_metrics=tuple(
                SectionMetrics(
                    section_id=item.section_id,
                    reviewed_rows=item.reviewed_rows,
                    event=_outcome_projection(item.event),
                    gender=_outcome_projection(item.gender),
                    age=_outcome_projection(item.age),
                    identity_unknown_or_blank=item.identity_unknown_or_blank,
                    identity_available=item.reviewed_rows - item.identity_unknown_or_blank,
                    identity_percentage=round(
                        100
                        * (item.reviewed_rows - item.identity_unknown_or_blank)
                        / item.reviewed_rows,
                        2,
                    )
                    if item.reviewed_rows
                    else 0.0,
                    gender_unknown_or_blank=item.gender_unknown_or_blank,
                    age_zero_or_blank=item.age_zero_or_blank,
                    rows_with_observation=item.rows_with_observation,
                    rows_without_observation=item.rows_without_observation,
                    distinct_observations=item.distinct_observations,
                    observation_frequencies=item.observation_frequencies,
                    observation_notes=getattr(item, "observation_notes", ()),
                    summary_status=item.summary_status,
                    stored_metric_comparisons=sum(
                        comparison.section_id == item.section_id
                        for comparison in snapshot.comparisons
                    ),
                    stored_metric_differences=sum(
                        comparison.section_id == item.section_id
                        and comparison.difference not in (None, 0.0)
                        for comparison in snapshot.comparisons
                    ),
                    stored_metric_unavailable=sum(
                        comparison.section_id == item.section_id and comparison.difference is None
                        for comparison in snapshot.comparisons
                    ),
                    sensor_mac=getattr(item, "sensor_mac", ""),
                    zone_name=getattr(item, "zone_name", ""),
                )
                for item in current.sections
            ),
            availability=AvailabilityMetrics(
                identity_unknown_or_blank=current.availability.identity_unknown_or_blank,
                gender_unknown_or_blank=current.availability.gender_unknown_or_blank,
                age_zero_or_blank=current.availability.age_zero_or_blank,
            ),
            identity_available=(
                current.reviewed_rows - current.availability.identity_unknown_or_blank
            ),
            identity_percentage=round(
                100
                * (current.reviewed_rows - current.availability.identity_unknown_or_blank)
                / current.reviewed_rows,
                2,
            )
            if current.reviewed_rows
            else 0.0,
            observations=ObservationSummary(
                rows_with_observation=current.observations.rows_with_observation,
                rows_without_observation=current.observations.rows_without_observation,
                distinct_observations=current.observations.distinct_observations,
                distribution=tuple(
                    ObservationDistributionItem(item.observation_id, item.rows)
                    for item in current.observations.distribution
                ),
            ),
        ),
        stored_metric_comparison=tuple(
            StoredMetricComparison(
                section_id=item.section_id,
                zone_id=item.zone_id,
                metric=item.metric,
                stored_value=item.stored_value,
                reproduced_value=item.reproduced_value,
                difference=item.difference,
                stored_source=item.stored_source,
            )
            for item in snapshot.comparisons
        ),
        warnings=tuple(
            ReportWarning(item.code, item.section_id, item.explanatory_text)
            for item in snapshot.warnings
        ),
        warning_counts=tuple(
            WarningCount(code, count)
            for code, count in sorted(Counter(item.code for item in snapshot.warnings).items())
        ),
        pending_metadata=PENDING_METADATA,
        provenance=provenance,
    )


def _outcome_projection(item: OutcomeMetricsSnapshot) -> AuditOutcomeMetrics:
    return AuditOutcomeMetrics(item.bien, item.mal, item.bien_percentage)


def _aggregate_projection(item: AggregateMetricsSnapshot) -> AggregateOutcomeMetrics:
    return AggregateOutcomeMetrics(
        event=_outcome_projection(item.event),
        gender=_outcome_projection(item.gender),
        age=_outcome_projection(item.age),
    )


def _stage_candidate(candidate: bytes, directory: Path) -> Path:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=directory, prefix=".report.", suffix=".html.tmp"
    )
    path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(candidate)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def _publish_without_overwrite(staged: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.link(staged, destination)
    _sync_directory(destination.parent)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _require_sha256(value: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise PublicationPreconditionError("Publication evidence contains an invalid SHA-256.")


def _evidence_from_document(document: object) -> ReportingPublicationEvidence:
    if not isinstance(document, dict):
        raise TypeError("publication evidence must be an object")
    expected = {
        "contract_identity",
        "execution_id",
        "variant",
        "renderer_identity",
        "candidate_sha256",
        "artifact",
    }
    if set(document) != expected:
        raise ValueError("publication evidence fields do not match its contract")
    if document["contract_identity"] != REPORTING_PUBLICATION_EVIDENCE_CONTRACT_ID:
        raise ValueError("unsupported publication evidence contract")
    artifact_document = document["artifact"]
    artifact = None
    if artifact_document is not None:
        if not isinstance(artifact_document, dict) or set(artifact_document) != {
            "artifact_type",
            "reference",
            "sha256",
            "publication_registered",
        }:
            raise ValueError("artifact registration fields do not match its contract")
        artifact = PublishedArtifactEvidence(
            artifact_type=_required_string(artifact_document["artifact_type"]),
            reference=_required_string(artifact_document["reference"]),
            sha256=_required_string(artifact_document["sha256"]),
            publication_registered=_required_bool(artifact_document["publication_registered"]),
        )
    return ReportingPublicationEvidence(
        contract_identity=_required_string(document["contract_identity"]),
        execution_id=_required_string(document["execution_id"]),
        variant=_required_string(document["variant"]),
        renderer_identity=_required_string(document["renderer_identity"]),
        candidate_sha256=(
            None
            if document["candidate_sha256"] is None
            else _required_string(document["candidate_sha256"])
        ),
        artifact=artifact,
    )


def _required_string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError("value must be a non-blank string")
    return value


def _required_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("value must be a boolean")
    return value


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
