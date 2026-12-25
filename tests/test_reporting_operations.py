from datetime import date
from pathlib import Path

import pytest
from openpyxl import load_workbook

from audit_system.operator_generation import OperatorGenerationRequest
from audit_system.reporting_execution import (
    ExecutionHistoryQuery,
    ExecutionOutcome,
    ReportingExecutionRegistry,
)
from audit_system.reporting_operations import ReportingOperations, RetryNotAllowedError
from audit_system.reporting_processing import ReportingProcessingPipeline
from audit_system.reporting_publication import (
    ArtifactCurrentState,
    ArtifactNotAvailableError,
    RendererComponent,
    ReportingPublicationPipeline,
)
from tests.test_completed_audit_report import (
    _build_canonical_completed_audit,
    _build_completed_audit,
)


def test_generate_runs_the_durable_pipeline_and_returns_a_safe_view(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx")

    view = ReportingOperations(storage_root=tmp_path / "storage").generate(
        workbook_reference=workbook,
        requested_variant="technical",
    )

    assert view.execution.outcome is ExecutionOutcome.SUCCESS
    assert view.artifact_registered is True
    assert view.artifact_state is ArtifactCurrentState.AVAILABLE
    assert view.artifact_reference is not None
    assert "PRIVATE-workbook.xlsx" not in view.artifact_reference


def test_canonical_apps_script_schema_runs_end_to_end_through_operator_reporting(
    tmp_path: Path,
) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    workbook = _build_canonical_completed_audit(tmp_path / "canonical-producer.xlsx")

    view = operations.generate_operator(
        OperatorGenerationRequest(
            workbook_reference=workbook,
            store="Tienda Sintética",
            assignment_date=date(2042, 1, 1),
            responsible_auditor="QA Sintético",
            prepared_by="QA Sintético",
            reporting_readiness_declared=True,
            requested_variant="technical",
        )
    )
    detail = operations.get_execution_detail(view.execution.execution_id)

    assert view.execution.outcome is ExecutionOutcome.SUCCESS
    assert view.artifact_registered is True
    assert view.artifact_state is ArtifactCurrentState.AVAILABLE
    assert detail.result is not None
    assert detail.result.reviewed_rows == 1
    assert detail.result.event_accuracy == 100.0
    assert detail.result.gender_accuracy == 0.0
    assert detail.result.age_accuracy == 100.0
    assert operations.read_available_artifact(view.execution.execution_id).content


def test_structural_schema_diagnostic_remains_a_safe_extraction_failure(
    tmp_path: Path,
) -> None:
    workbook_path = _build_canonical_completed_audit(tmp_path / "private-structure.xlsx")
    workbook = load_workbook(workbook_path)
    workbook["SYNTHETIC CAMERA"]["M1"] = None
    workbook.save(workbook_path)

    view = ReportingOperations(storage_root=tmp_path / "storage").generate(
        workbook_reference=workbook_path,
        requested_variant="technical",
    )

    assert view.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert view.execution.failure is not None
    assert view.execution.failure.category == "EXTRACTION_FAILURE"
    assert "private-structure.xlsx" not in view.execution.failure.controlled_diagnostic
    assert "SYNTHETIC CAMERA" not in view.execution.failure.controlled_diagnostic
    assert view.artifact_registered is False


def test_generate_operator_preserves_declared_request_and_uses_operator_origin(
    tmp_path: Path,
) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    request = OperatorGenerationRequest(
        workbook_reference=_build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx"),
        store="Tienda Centro",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="Analista QA",
        prepared_by="Operador Reporte",
        reporting_readiness_declared=True,
        requested_variant="executive",
        client=None,
    )

    view = operations.generate_operator(request)
    reopened = ReportingExecutionRegistry(archive_root=tmp_path / "storage").get_execution(
        view.execution.execution_id
    )

    assert reopened.outcome is ExecutionOutcome.SUCCESS
    assert reopened.technical_origin == "OPERATOR_EXPERIENCE"
    assert reopened.operator_request is not None
    assert reopened.operator_request.store == "Tienda Centro"
    assert reopened.operator_request.assignment_date == date(2026, 8, 29)
    assert reopened.operator_request.client is None
    processing = (
        ReportingPublicationPipeline(storage_root=tmp_path / "storage")
        .reopen(view.execution.execution_id)
        .processing
    )
    assert processing.evidence is not None
    assert processing.evidence.metadata_was_supplied is True
    assert processing.evidence.effective_metadata is not None
    assert processing.evidence.effective_metadata["tienda"] == "Tienda Centro"
    assert "cliente" not in processing.evidence.effective_metadata
    assert "revisado por" not in processing.evidence.effective_metadata
    detail = operations.get_execution_detail(view.execution.execution_id)
    assert detail.request_context is not None
    assert detail.request_context.store == "Tienda Centro"
    assert detail.request_context.assignment_date == date(2026, 8, 29)
    assert detail.request_context.reviewed_by is None

    html = operations.read_available_artifact(view.execution.execution_id).content.decode("utf-8")
    assert "Tienda Centro" in html
    assert "Fecha de asignación" in html
    assert "Analista QA" in html
    assert "Operador Reporte" in html
    assert "Revisado por" in html
    assert "Pendiente" in html
    assert "<span>Cliente</span>" not in html
    assert "N/A" not in html
    assert "PRIVATE-workbook.xlsx" not in html


def test_injected_technical_renderer_receives_only_allowlisted_operator_context(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    received = None

    def renderer(_report, metadata):
        nonlocal received
        received = dict(metadata)
        return "<html><body>synthetic</body></html>"

    operations = ReportingOperations(
        storage_root=storage,
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={"technical": RendererComponent("synthetic.technical-renderer/1", renderer)},
        ),
    )
    request = OperatorGenerationRequest(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        store="Tienda Centro",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="QA Uno",
        prepared_by="QA Dos",
        reporting_readiness_declared=True,
        requested_variant="technical",
        task_reference="https://example.invalid/private-reference",
    )

    result = operations.generate_operator(request)

    assert result.execution.outcome is ExecutionOutcome.SUCCESS
    assert received is not None
    assert received["tienda"] == "Tienda Centro"
    assert received["auditor responsable"] == "QA Uno"
    assert received["elaborado por"] == "QA Dos"
    assert "referencia de tarea" not in received
    assert set(received) == {
        "tienda",
        "fecha de asignacion",
        "auditor responsable",
        "elaborado por",
        "producto",
        "reporting readiness declared",
    }


def test_operator_request_divergence_is_captured_before_publication(tmp_path: Path) -> None:
    storage = tmp_path / "storage"

    def divergent_transformer(_metadata):
        return {"tienda": "different"}

    operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            metadata_transformer=divergent_transformer,
            metadata_transformation_identity="synthetic.divergent-transformer/1",
        ),
    )
    request = OperatorGenerationRequest(
        workbook_reference=_build_completed_audit(tmp_path / "audit.xlsx"),
        store="Tienda Centro",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="QA",
        prepared_by="QA",
        reporting_readiness_declared=True,
        requested_variant="executive",
    )

    result = operations.generate_operator(request)

    assert result.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert result.execution.failure is not None
    assert result.execution.failure.category == "OPERATOR_REQUEST_COHERENCE_FAILURE"
    assert result.artifact_registered is False


def test_execution_detail_projects_success_result_without_raw_durable_records(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx"),
        requested_variant="technical",
    )

    detail = operations.get_execution_detail(completed.execution.execution_id)
    durable_result = (
        ReportingPublicationPipeline(storage_root=storage)
        .reopen(completed.execution.execution_id)
        .processing.structured_result
    )

    assert detail.execution_id == completed.execution.execution_id
    assert detail.created_at == completed.execution.created_at
    assert detail.requested_variant == "technical"
    assert detail.outcome is ExecutionOutcome.SUCCESS
    assert detail.failure is None
    assert detail.last_attempted_stage == "artifact_publication"
    assert detail.checkpoints == (
        "workbook_preservation",
        "metadata_interpretation",
        "structured_result_registration",
        "rendering",
        "artifact_publication",
    )
    assert detail.retry_of_execution_id is None
    assert detail.artifact_state is ArtifactCurrentState.AVAILABLE
    assert detail.result is not None
    assert durable_result is not None
    current = durable_result.snapshot.current_audit
    assert detail.result.reviewed_rows == current.reviewed_rows
    assert detail.result.event_accuracy == current.global_metrics.event.bien_percentage
    assert detail.result.gender_accuracy == current.global_metrics.gender.bien_percentage
    assert detail.result.age_accuracy == current.global_metrics.age.bien_percentage
    assert detail.result.warning_count == len(detail.result.warnings)
    assert [warning.code for warning in detail.result.warnings] == [
        warning.code for warning in durable_result.snapshot.warnings
    ]
    assert not hasattr(detail, "execution")
    assert not hasattr(detail, "artifact_path")
    assert "PRIVATE-workbook.xlsx" not in repr(detail)


def test_execution_detail_projects_only_safe_captured_failure_fields(tmp_path: Path) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    failed = operations.generate(
        workbook_reference=tmp_path / "PRIVATE-missing-workbook.xlsx",
        requested_variant="technical",
    )

    detail = operations.get_execution_detail(failed.execution.execution_id)

    assert detail.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert detail.failure is not None
    assert detail.failure.stage == "workbook_preservation"
    assert detail.failure.category == "WORKBOOK_NOT_FOUND"
    assert detail.failure.safe_message == "El workbook solicitado no está disponible."
    assert detail.result is None
    assert detail.artifact_state is None
    assert not hasattr(detail.failure, "controlled_diagnostic")
    serialized = repr(detail)
    assert "PRIVATE-missing-workbook.xlsx" not in serialized
    assert str(tmp_path.resolve()) not in serialized


def test_execution_detail_preserves_absent_outcome_without_inventing_activity(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    processing = ReportingProcessingPipeline(
        storage_root=storage,
        execution_id_factory=lambda: "outcome-not-recorded",
    )
    processing.execute(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
        technical_origin="CLI",
    )

    detail = ReportingOperations(storage_root=storage).get_execution_detail("outcome-not-recorded")

    assert detail.outcome is None
    assert detail.failure is None
    assert detail.result is not None
    assert detail.artifact_state is None
    assert not hasattr(detail, "is_running")


def test_available_artifact_content_returns_registered_bytes_without_a_path(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx"),
        requested_variant="technical",
    )
    publication = ReportingPublicationPipeline(storage_root=storage).reopen(
        completed.execution.execution_id
    )
    expected_bytes = publication.artifact_path.read_bytes()

    artifact = operations.read_available_artifact(completed.execution.execution_id)

    assert artifact.content == expected_bytes
    assert artifact.media_type == "text/html; charset=utf-8"
    assert artifact.download_name == "audit-report.html"
    assert not hasattr(artifact, "path")
    assert "PRIVATE-workbook.xlsx" not in repr(artifact)
    assert str(storage.resolve()) not in repr(artifact)


@pytest.mark.parametrize("damage", ["remove", "modify"])
def test_artifact_content_rejects_unavailable_or_non_integral_bytes(
    tmp_path: Path, damage: str
) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    publication = ReportingPublicationPipeline(storage_root=storage).reopen(
        completed.execution.execution_id
    )
    if damage == "remove":
        publication.artifact_path.unlink()
    else:
        publication.artifact_path.write_bytes(b"modified synthetic bytes")

    with pytest.raises(ArtifactNotAvailableError, match="not currently available"):
        operations.read_available_artifact(completed.execution.execution_id)


def test_reopen_observes_artifact_loss_without_changing_historical_success(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    artifact = storage / completed.artifact_reference
    artifact.unlink()

    reopened = ReportingOperations(storage_root=storage).reopen(completed.execution.execution_id)

    assert reopened.execution.outcome is ExecutionOutcome.SUCCESS
    assert reopened.artifact_registered is True
    assert reopened.artifact_state is ArtifactCurrentState.UNAVAILABLE


def test_reopen_does_not_execute_processing_or_presentation_dependencies(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    initial = ReportingOperations(storage_root=storage)
    completed = initial.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    failed = initial.generate(
        workbook_reference=tmp_path / "missing.xlsx",
        requested_variant="technical",
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("reopen must remain read-only")

    processing = ReportingProcessingPipeline(
        storage_root=storage,
        extractor=forbidden,
        processing_implementation_identity="synthetic.forbidden-extractor/1",
        metadata_transformer=forbidden,
        metadata_transformation_identity="synthetic.forbidden-metadata/1",
    )
    publication = ReportingPublicationPipeline(
        storage_root=storage,
        renderers={"technical": RendererComponent("synthetic.forbidden-renderer/1", forbidden)},
    )
    operations = ReportingOperations(
        storage_root=storage,
        processing=processing,
        publication=publication,
    )

    reopened = operations.reopen(completed.execution.execution_id)
    reopened_failure = operations.reopen(failed.execution.execution_id)

    assert reopened.execution.outcome is ExecutionOutcome.SUCCESS
    assert reopened.artifact_state is ArtifactCurrentState.AVAILABLE
    assert reopened_failure.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE


def test_list_is_the_existing_safe_v1_projection(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    completed = ReportingOperations(storage_root=storage).generate(
        workbook_reference=_build_completed_audit(tmp_path / "PRIVATE.xlsx"),
        requested_variant="technical",
    )

    listed = ReportingOperations(storage_root=storage).list_executions()

    assert [item.execution_id for item in listed] == [completed.execution.execution_id]
    assert not hasattr(listed[0], "artifact_reference")
    assert not hasattr(listed[0], "metadata")


def test_empty_list_is_valid(tmp_path: Path) -> None:
    assert ReportingOperations(storage_root=tmp_path / "storage").list_executions() == ()


def test_operator_history_uses_only_v1_and_returns_the_paginated_safe_projection(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    generated = ReportingOperations(storage_root=storage).generate_operator(
        OperatorGenerationRequest(
            workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
            store="Tienda Centro",
            assignment_date=date(2026, 8, 29),
            responsible_auditor="Analista QA",
            prepared_by="Operador Reporte",
            reporting_readiness_declared=True,
            requested_variant="executive",
        )
    )

    class ForbiddenProcessing:
        def reopen(self, _execution_id: str):
            raise AssertionError("history must not open V3")

    class ForbiddenPublication:
        def reopen(self, _execution_id: str):
            raise AssertionError("history must not open V4")

        def read_available_artifact(self, _execution_id: str):
            raise AssertionError("history must not verify artifacts")

    operations = ReportingOperations(
        storage_root=storage,
        processing=ForbiddenProcessing(),
        publication=ForbiddenPublication(),
    )

    page = operations.query_execution_history(ExecutionHistoryQuery(page=1, limit=20))

    assert [item.execution_id for item in page.items] == [generated.execution.execution_id]
    assert page.items[0].store == "Tienda Centro"
    assert page.items[0].assignment_date == date(2026, 8, 29)


def test_generate_stops_before_publication_when_v3_captures_failure(tmp_path: Path) -> None:
    class ForbiddenPublication:
        def publish(self, _execution_id: str):
            raise AssertionError("V4 must not run after a captured V3 failure")

    failed = ReportingOperations(
        storage_root=tmp_path / "storage",
        publication=ForbiddenPublication(),
    ).generate(
        workbook_reference=tmp_path / "missing.xlsx",
        requested_variant="technical",
    )

    assert failed.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert failed.artifact_registered is False


def test_execution_detail_projects_authoritative_retryability(tmp_path: Path) -> None:
    storage = tmp_path / "storage"

    def fail_renderer(_report, _metadata):
        raise RuntimeError("synthetic renderer failure")

    eligible_operations = ReportingOperations(
        storage_root=storage,
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "technical": RendererComponent("synthetic.renderer.failure/1", fail_renderer)
            },
        ),
    )
    eligible = eligible_operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "eligible.xlsx"),
        requested_variant="technical",
    )
    insufficient = eligible_operations.generate(
        workbook_reference=tmp_path / "missing.xlsx",
        requested_variant="technical",
    )
    missing_metadata = eligible_operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "missing-metadata.xlsx"),
        metadata_reference=tmp_path / "missing-metadata.json",
        requested_variant="technical",
    )
    success = ReportingOperations(storage_root=storage).generate(
        workbook_reference=_build_completed_audit(tmp_path / "success.xlsx"),
        requested_variant="executive",
    )

    eligible_detail = ReportingOperations(storage_root=storage).get_execution_detail(
        eligible.execution.execution_id
    )
    insufficient_detail = ReportingOperations(storage_root=storage).get_execution_detail(
        insufficient.execution.execution_id
    )
    success_detail = ReportingOperations(storage_root=storage).get_execution_detail(
        success.execution.execution_id
    )
    missing_metadata_detail = ReportingOperations(storage_root=storage).get_execution_detail(
        missing_metadata.execution.execution_id
    )

    assert eligible_detail.retry_eligibility.retryable is True
    assert eligible_detail.retry_eligibility.safe_reason is None
    assert insufficient_detail.retry_eligibility.retryable is False
    assert "datos históricos" in insufficient_detail.retry_eligibility.safe_reason
    assert missing_metadata_detail.retry_eligibility.retryable is False
    assert "datos históricos" in missing_metadata_detail.retry_eligibility.safe_reason
    assert success_detail.retry_eligibility.retryable is False
    assert "no es apta" in success_detail.retry_eligibility.safe_reason


def test_retry_reprocesses_parent_preserved_inputs_into_a_new_execution(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    workbook = _build_completed_audit(tmp_path / "original.xlsx")
    metadata = tmp_path / "original-metadata.json"
    metadata.write_text('{"cliente": "Synthetic"}', encoding="utf-8")

    def fail_renderer(_report, _metadata):
        raise RuntimeError("synthetic renderer failure")

    parent_operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "parent-execution",
        ),
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "executive": RendererComponent("synthetic.renderer.failure/1", fail_renderer)
            },
        ),
    )
    parent = parent_operations.generate(
        workbook_reference=workbook,
        metadata_reference=metadata,
        requested_variant="executive",
    )
    parent_before_retry = ReportingPublicationPipeline(storage_root=storage).reopen(
        "parent-execution"
    )
    parent_workbook_bytes = parent_before_retry.processing.workbook_path.read_bytes()
    parent_metadata_bytes = parent_before_retry.processing.metadata_source_path.read_bytes()
    workbook.unlink()
    metadata.unlink()
    child_operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "child-execution",
        ),
    )

    child = child_operations.retry("parent-execution")

    assert parent.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert child.execution.execution_id == "child-execution"
    assert child.execution.retry_of_execution_id == "parent-execution"
    assert child.execution.requested_variant == "executive"
    assert child.execution.technical_origin == "CLI"
    assert child.execution.outcome is ExecutionOutcome.SUCCESS
    assert child.artifact_registered is True
    assert child_operations.reopen("parent-execution").execution == parent.execution
    parent_after_retry = ReportingPublicationPipeline(storage_root=storage).reopen(
        "parent-execution"
    )
    child_history = ReportingPublicationPipeline(storage_root=storage).reopen("child-execution")
    assert parent_after_retry == parent_before_retry
    assert child_history.processing.evidence.metadata_was_supplied is True
    assert child_history.processing.workbook_path != parent_after_retry.processing.workbook_path
    assert child_history.processing.workbook_path.read_bytes() == parent_workbook_bytes
    assert child_history.processing.metadata_source_path != (
        parent_after_retry.processing.metadata_source_path
    )
    assert child_history.processing.metadata_source_path.read_bytes() == parent_metadata_bytes
    assert child_history.processing.evidence.structured_result_reference != (
        parent_after_retry.processing.evidence.structured_result_reference
    )


def test_retry_announces_core_child_and_preserves_operator_request_facts(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    workbook = _build_completed_audit(tmp_path / "operator-parent.xlsx")

    def fail_renderer(_report, _metadata):
        raise RuntimeError("synthetic renderer failure")

    parent = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "operator-parent",
        ),
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "executive": RendererComponent("synthetic.renderer.failure/1", fail_renderer)
            },
        ),
    ).generate_operator(
        OperatorGenerationRequest(
            workbook_reference=workbook,
            store="Tienda Sintética",
            assignment_date=date(2042, 2, 3),
            responsible_auditor="Auditor Sintético",
            prepared_by="Operador Sintético",
            reporting_readiness_declared=True,
            requested_variant="executive",
        )
    )
    announced: list[str] = []
    child_operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "operator-child",
        ),
    )

    child = child_operations.retry(
        parent.execution.execution_id,
        technical_origin="OPERATOR_EXPERIENCE",
        on_execution_created=announced.append,
    )

    assert announced == ["operator-child"]
    assert child.execution.execution_id == "operator-child"
    assert child.execution.retry_of_execution_id == "operator-parent"
    assert child.execution.operator_request == parent.execution.operator_request
    assert child.execution.technical_origin == "OPERATOR_EXPERIENCE"
    assert child_operations.get_execution_detail("operator-child").request_context is not None
    cli_child = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "cli-triggered-child",
        ),
    ).retry(parent.execution.execution_id)
    assert cli_child.execution.technical_origin == "CLI"
    assert cli_child.execution.operator_request == parent.execution.operator_request


def test_operator_retry_captures_v1_v3_divergence_before_publication(tmp_path: Path) -> None:
    storage = tmp_path / "storage"

    def fail_renderer(_report, _metadata):
        raise RuntimeError("synthetic renderer failure")

    parent = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "coherent-parent",
        ),
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "executive": RendererComponent("synthetic.renderer.failure/1", fail_renderer)
            },
        ),
    ).generate_operator(
        OperatorGenerationRequest(
            workbook_reference=_build_completed_audit(tmp_path / "parent.xlsx"),
            store="Tienda Sintética",
            assignment_date=date(2042, 2, 3),
            responsible_auditor="Auditor Sintético",
            prepared_by="Operador Sintético",
            reporting_readiness_declared=True,
            requested_variant="executive",
        )
    )

    child = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "divergent-child",
            metadata_transformer=lambda _metadata: {"tienda": "distinta"},
            metadata_transformation_identity="synthetic.divergent-transformer/1",
        ),
    ).retry(parent.execution.execution_id)

    assert child.execution.execution_id == "divergent-child"
    assert child.execution.retry_of_execution_id == "coherent-parent"
    assert child.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert child.execution.failure is not None
    assert child.execution.failure.category == "OPERATOR_REQUEST_COHERENCE_FAILURE"
    assert child.artifact_registered is False


def test_retry_failure_after_handshake_keeps_child_id_and_next_retry_uses_immediate_parent(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"

    def fail_renderer(_report, _metadata):
        raise RuntimeError("synthetic renderer failure")

    parent = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "retry-chain-parent",
        ),
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "technical": RendererComponent("synthetic.renderer.failure/1", fail_renderer)
            },
        ),
    ).generate(
        workbook_reference=_build_completed_audit(tmp_path / "chain.xlsx"),
        requested_variant="technical",
    )
    announced: list[str] = []

    def fail_extractor(_workbook: Path):
        raise RuntimeError("synthetic extraction failure")

    child = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "retry-chain-child",
            extractor=fail_extractor,
            processing_implementation_identity="synthetic.extractor.failure/1",
        ),
    ).retry(parent.execution.execution_id, on_execution_created=announced.append)

    assert announced == ["retry-chain-child"]
    assert child.execution.execution_id == "retry-chain-child"
    assert child.execution.retry_of_execution_id == "retry-chain-parent"
    assert child.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    grandchild = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "retry-chain-grandchild",
        ),
    ).retry(child.execution.execution_id)
    assert grandchild.execution.retry_of_execution_id == "retry-chain-child"
    assert grandchild.execution.outcome is ExecutionOutcome.SUCCESS


def test_retry_preserves_real_metadata_absence(tmp_path: Path) -> None:
    storage = tmp_path / "storage"

    def fail_renderer(_report, _metadata):
        raise RuntimeError("synthetic renderer failure")

    parent = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "parent-without-metadata",
        ),
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "technical": RendererComponent("synthetic.renderer.failure/1", fail_renderer)
            },
        ),
    ).generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    child_operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "child-without-metadata",
        ),
    )

    child = child_operations.retry(parent.execution.execution_id)
    parent_history = ReportingPublicationPipeline(storage_root=storage).reopen(
        parent.execution.execution_id
    )
    child_history = ReportingPublicationPipeline(storage_root=storage).reopen(
        child.execution.execution_id
    )

    assert child.execution.outcome is ExecutionOutcome.SUCCESS
    assert parent_history.processing.evidence.metadata_was_supplied is False
    assert parent_history.processing.evidence.metadata_source is None
    assert child_history.processing.evidence.metadata_was_supplied is False
    assert child_history.processing.evidence.metadata_source is None
    assert child_history.processing.evidence.effective_metadata == {}


@pytest.mark.parametrize("terminal", ["success", "incomplete"])
def test_retry_rejects_non_failed_history(tmp_path: Path, terminal: str) -> None:
    storage = tmp_path / "storage"
    processing = ReportingProcessingPipeline(
        storage_root=storage,
        execution_id_factory=lambda: "source-execution",
    )
    if terminal == "success":
        ReportingOperations(storage_root=storage, processing=processing).generate(
            workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
            requested_variant="technical",
        )
    else:
        processing.execute(
            workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
            requested_variant="technical",
            technical_origin="CLI",
        )

    with pytest.raises(RetryNotAllowedError):
        ReportingOperations(storage_root=storage).retry("source-execution")


def test_retry_rejects_an_unknown_invocation_origin_before_reading_history(
    tmp_path: Path,
) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")

    with pytest.raises(ValueError, match="technical_origin"):
        operations.retry("missing", technical_origin="OTHER")  # type: ignore[arg-type]

    assert operations.list_executions() == ()


def test_list_reads_only_v1_projection_without_processing_or_publication_evidence(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    execution = ReportingExecutionRegistry(archive_root=storage).create_execution(
        technical_origin="CLI",
        requested_variant="technical",
    )

    class ForbiddenReader:
        def reopen(self, _execution_id: str):
            raise AssertionError("list must not open V3 or V4 evidence")

    listed = ReportingOperations(
        storage_root=storage,
        processing=ForbiddenReader(),
        publication=ForbiddenReader(),
    ).list_executions()

    assert [item.execution_id for item in listed] == [execution.execution_id]
