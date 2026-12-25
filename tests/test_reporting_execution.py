import json
from base64 import urlsafe_b64encode
from dataclasses import fields
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest

from audit_system.reporting_execution import (
    NO_FINAL_OUTCOME_RECORDED,
    REPORTING_EXECUTION_CONTRACT_ID,
    ConcurrentExecutionUpdateError,
    CorruptExecutionRecordError,
    ExecutionAlreadyExistsError,
    ExecutionHistoryEntry,
    ExecutionHistoryQuery,
    ExecutionNotFoundError,
    ExecutionOutcome,
    HistoricalOutcomeFilter,
    InvalidExecutionRequestError,
    InvalidExecutionTransitionError,
    InvalidHistoryQueryError,
    LocalExecutionExclusionError,
    MissingExecutionContractError,
    OperatorRequestFacts,
    ReportingExecutionRegistry,
    SuppliedIdentity,
    UnsupportedExecutionContractError,
)


def _only_record_path(archive_root: Path) -> Path:
    records = tuple((archive_root / "executions").glob("*.json"))
    assert len(records) == 1
    return records[0]


def test_execution_is_durable_before_it_is_returned_and_reopens_without_outcome(
    tmp_path: Path,
) -> None:
    archive_root = tmp_path / "reporting-executions"
    created_at = datetime(2042, 1, 2, 3, 4, tzinfo=UTC)
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "execution-001",
        clock=lambda: created_at,
    )

    created = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
    )

    reopened = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "different-active-id-configuration",
        clock=lambda: datetime(2099, 12, 31, tzinfo=UTC),
    ).get_execution(created.execution_id)
    assert reopened == created
    assert reopened.execution_contract_identity == REPORTING_EXECUTION_CONTRACT_ID
    assert reopened.execution_id == "execution-001"
    assert reopened.created_at == created_at
    assert reopened.technical_origin == "CLI"
    assert reopened.declared_initiator is None
    assert reopened.requested_variant == "technical"
    assert reopened.supplied_identities == ()
    assert reopened.retry_of_execution_id is None
    assert reopened.last_attempted_stage is None
    assert reopened.checkpoints == ()
    assert reopened.outcome is None
    assert reopened.outcome_label == NO_FINAL_OUTCOME_RECORDED
    assert reopened.failure is None


def test_pre_v4_execution_record_reopens_without_migration_or_renderer_defaults(
    tmp_path: Path,
) -> None:
    archive_root = tmp_path / "historical-archive"
    execution_id = "historical-v3-execution"
    encoded_id = urlsafe_b64encode(execution_id.encode("utf-8")).decode("ascii")
    record_path = archive_root / "executions" / f"id-{encoded_id}.json"
    record_path.parent.mkdir(parents=True)
    historical_document = {
        "execution_contract_identity": "audit-report.reporting-execution.record/1",
        "execution_id": execution_id,
        "revision": 9,
        "created_at": "2042-01-02T03:04:00+00:00",
        "technical_origin": "CLI",
        "declared_initiator": None,
        "requested_variant": "technical",
        "supplied_identities": [
            {
                "name": "metadata_transformation",
                "value": "audit_system.reporting-metadata.normalize/1",
            },
            {
                "name": "processing_implementation",
                "value": "audit_system.completed-audit-report.extract-completed-audit/1",
            },
            {
                "name": "structured_result_contract",
                "value": "audit-report.completed-audit-result/1",
            },
        ],
        "retry_of_execution_id": None,
        "last_attempted_stage": {
            "stage": "structured_result_registration",
            "recorded_at": "2042-01-02T03:10:00+00:00",
        },
        "checkpoints": [
            {
                "stage": "workbook_preservation",
                "recorded_at": "2042-01-02T03:06:00+00:00",
            },
            {
                "stage": "metadata_interpretation",
                "recorded_at": "2042-01-02T03:08:00+00:00",
            },
            {
                "stage": "structured_result_registration",
                "recorded_at": "2042-01-02T03:10:00+00:00",
            },
        ],
        "outcome": None,
        "outcome_recorded_at": None,
        "failure": None,
    }
    record_path.write_text(json.dumps(historical_document), encoding="utf-8")
    original_bytes = record_path.read_bytes()

    reopened = ReportingExecutionRegistry(archive_root=archive_root).get_execution(execution_id)

    assert reopened.execution_contract_identity == REPORTING_EXECUTION_CONTRACT_ID
    assert reopened.revision == 9
    assert reopened.last_attempted_stage.stage == "structured_result_registration"
    assert tuple(item.stage for item in reopened.checkpoints) == (
        "workbook_preservation",
        "metadata_interpretation",
        "structured_result_registration",
    )
    assert {item.name for item in reopened.supplied_identities} == {
        "metadata_transformation",
        "processing_implementation",
        "structured_result_contract",
    }
    assert all("renderer" not in item.name for item in reopened.supplied_identities)
    assert reopened.outcome is None
    assert reopened.operator_request is None
    assert record_path.read_bytes() == original_bytes


def test_operator_request_facts_are_preserved_as_an_additive_v1_request(
    tmp_path: Path,
) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "operator-request",
    )
    facts = OperatorRequestFacts(
        store="Tienda Centro",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="Analista QA",
        prepared_by="Operador Reporte",
        product_service="People counting demo",
        client=None,
        event_date=date(2026, 8, 28),
        event_start_time=time(9, 0),
        event_end_time=time(10, 0),
        event_timezone=None,
        reason="RevisiÃ³n rutinaria",
        declared_scope=None,
        task_reference="TASK-42",
        reporting_readiness_declared=True,
    )

    created = registry.create_execution(
        technical_origin="OPERATOR_EXPERIENCE",
        requested_variant="executive",
        operator_request=facts,
    )

    assert created.operator_request == facts
    assert registry.get_execution(created.execution_id).operator_request == facts


def test_corrupt_operator_request_facts_fail_without_defaults(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "operator-request",
    )
    registry.create_execution(
        technical_origin="OPERATOR_EXPERIENCE",
        requested_variant="executive",
        operator_request=OperatorRequestFacts(
            store="Tienda",
            assignment_date=date(2026, 8, 29),
            responsible_auditor="QA",
            prepared_by="QA",
            product_service="People counting demo",
            client=None,
            event_date=None,
            event_start_time=None,
            event_end_time=None,
            event_timezone=None,
            reason=None,
            declared_scope=None,
            task_reference=None,
            reporting_readiness_declared=True,
        ),
    )
    path = _only_record_path(archive_root)
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["operator_request"]["store"]
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptExecutionRecordError):
        registry.get_execution("operator-request")


def test_technical_origin_is_required(tmp_path: Path) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "missing-origin",
    )

    with pytest.raises(InvalidExecutionRequestError, match="technical_origin"):
        registry.create_execution(technical_origin="   ", requested_variant="technical")

    assert registry.list_executions() == ()


def test_attempted_stage_and_completed_checkpoint_are_recorded_separately(
    tmp_path: Path,
) -> None:
    instants = iter(
        (
            datetime(2042, 1, 2, 3, 4, tzinfo=UTC),
            datetime(2042, 1, 2, 3, 5, tzinfo=UTC),
            datetime(2042, 1, 2, 3, 6, tzinfo=UTC),
            datetime(2042, 1, 2, 3, 7, tzinfo=UTC),
        )
    )
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "execution-progress",
        clock=lambda: next(instants),
    )
    execution = registry.create_execution(
        technical_origin="CLI",
        requested_variant="executive",
    )

    registry.record_stage_attempt(execution.execution_id, "workbook_preservation")
    after_attempt = registry.get_execution(execution.execution_id)
    assert after_attempt.last_attempted_stage.stage == "workbook_preservation"
    assert after_attempt.checkpoints == ()

    registry.record_checkpoint(execution.execution_id, "workbook_preservation")
    registry.record_stage_attempt(execution.execution_id, "metadata_interpretation")
    reopened = registry.get_execution(execution.execution_id)
    assert reopened.last_attempted_stage.stage == "metadata_interpretation"
    assert [checkpoint.stage for checkpoint in reopened.checkpoints] == ["workbook_preservation"]


def test_success_is_an_explicit_terminal_outcome(tmp_path: Path) -> None:
    instants = iter(
        (
            datetime(2042, 1, 2, 3, 4, tzinfo=UTC),
            datetime(2042, 1, 2, 3, 5, tzinfo=UTC),
        )
    )
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "execution-success",
        clock=lambda: next(instants),
    )
    execution = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
    )

    completed = registry.record_success(execution.execution_id)

    assert completed.outcome is ExecutionOutcome.SUCCESS
    assert completed.outcome_label == "éxito"
    assert completed.outcome_recorded_at == datetime(2042, 1, 2, 3, 5, tzinfo=UTC)
    assert completed.failure is None
    assert registry.get_execution(execution.execution_id) == completed

    with pytest.raises(InvalidExecutionTransitionError, match="cannot be changed"):
        registry.record_stage_attempt(execution.execution_id, "later_stage")
    assert registry.get_execution(execution.execution_id) == completed


def test_stale_snapshot_cannot_overwrite_a_newer_terminal_outcome(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    creator = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "concurrent-execution",
    )
    execution = creator.create_execution(technical_origin="CLI", requested_variant="technical")
    registry_a = ReportingExecutionRegistry(archive_root=archive_root)
    registry_b = ReportingExecutionRegistry(archive_root=archive_root)
    snapshot_a = registry_a.get_execution(execution.execution_id)
    snapshot_b = registry_b.get_execution(execution.execution_id)

    completed = registry_a.record_success(
        execution.execution_id,
        expected_revision=snapshot_a.revision,
    )

    with pytest.raises(ConcurrentExecutionUpdateError, match="stale"):
        registry_b.record_stage_attempt(
            execution.execution_id,
            "rendering",
            expected_revision=snapshot_b.revision,
        )

    assert registry_a.get_execution(execution.execution_id) == completed
    assert completed.outcome is ExecutionOutcome.SUCCESS


def test_persistent_lock_reports_only_unavailable_local_exclusion(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "locked-execution",
    )
    execution = registry.create_execution(technical_origin="CLI", requested_variant="technical")
    lock_path = _only_record_path(archive_root).with_suffix(".lock")
    lock_path.mkdir()

    with pytest.raises(LocalExecutionExclusionError) as captured:
        registry.record_success(execution.execution_id)

    message = str(captured.value).lower()
    assert "local exclusion could not be acquired" in message
    for unsupported_inference in (
        "active",
        "running",
        "another process",
        "being updated",
        "concurrently",
    ):
        assert unsupported_inference not in message
    assert registry.get_execution(execution.execution_id) == execution
    assert registry.get_execution(execution.execution_id).outcome is None


def test_captured_failure_records_only_controlled_diagnostics(tmp_path: Path) -> None:
    instants = iter(
        (
            datetime(2042, 1, 2, 3, 4, tzinfo=UTC),
            datetime(2042, 1, 2, 3, 5, tzinfo=UTC),
            datetime(2042, 1, 2, 3, 6, tzinfo=UTC),
        )
    )
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "execution-failure",
        clock=lambda: next(instants),
    )
    execution = registry.create_execution(
        technical_origin="CLI",
        requested_variant="executive",
    )
    registry.record_stage_attempt(execution.execution_id, "metadata_interpretation")

    failed = registry.record_failure(
        execution.execution_id,
        stage="artifact_publication",
        category="INVALID_METADATA",
        safe_message="La metadata no contiene un objeto JSON válido.",
        controlled_diagnostic="Se esperaba un objeto en el nivel superior.",
    )

    assert failed.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert failed.outcome_label == "fallo capturado"
    assert failed.outcome_recorded_at == datetime(2042, 1, 2, 3, 6, tzinfo=UTC)
    assert failed.last_attempted_stage.stage == "metadata_interpretation"
    assert failed.failure.stage == "artifact_publication"
    assert failed.failure.occurred_at == failed.outcome_recorded_at
    assert failed.failure.category == "INVALID_METADATA"
    assert failed.failure.safe_message == "La metadata no contiene un objeto JSON válido."
    assert failed.failure.controlled_diagnostic == ("Se esperaba un objeto en el nivel superior.")
    assert not hasattr(failed.failure, "traceback")
    reopened = registry.get_execution(execution.execution_id)
    assert reopened == failed
    assert reopened.last_attempted_stage.stage == "metadata_interpretation"
    assert reopened.failure.stage == "artifact_publication"


def test_optional_identities_preserve_exactly_what_the_caller_supplies(
    tmp_path: Path,
) -> None:
    archive_root = tmp_path / "archive"
    identifiers = iter(("execution-without-identities", "execution-with-subset"))
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: next(identifiers),
    )
    without_identities = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
    )
    with_subset = registry.create_execution(
        technical_origin="CLI",
        requested_variant="executive",
        supplied_identities={
            "caller.identity.omega": "release-2042.4",
            "caller.identity.alpha": "sha256:abc123",
        },
    )

    reopened = ReportingExecutionRegistry(archive_root=archive_root)
    assert reopened.get_execution(without_identities.execution_id).supplied_identities == ()
    assert reopened.get_execution(with_subset.execution_id).supplied_identities == (
        SuppliedIdentity("caller.identity.alpha", "sha256:abc123"),
        SuppliedIdentity("caller.identity.omega", "release-2042.4"),
    )
    absence_path = next(
        path
        for path in (archive_root / "executions").glob("*.json")
        if json.loads(path.read_text(encoding="utf-8"))["execution_id"]
        == "execution-without-identities"
    )
    serialized_absence = absence_path.read_text(encoding="utf-8")
    for placeholder in ('"unknown"', '"v1"', '"current"', '"default"'):
        assert placeholder not in serialized_absence


def test_direct_retries_have_new_ids_and_do_not_mutate_the_parent(tmp_path: Path) -> None:
    identifiers = iter(("execution-a", "execution-b", "execution-c"))
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: next(identifiers),
    )
    parent = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
    )

    retry_b = registry.create_execution(
        technical_origin="CLI",
        requested_variant="executive",
        retry_of_execution_id=parent.execution_id,
    )
    retry_c = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
        retry_of_execution_id=parent.execution_id,
    )

    assert retry_b.execution_id != parent.execution_id
    assert retry_c.execution_id != parent.execution_id
    assert registry.get_execution(parent.execution_id) == parent
    assert registry.get_retry_parent(retry_b.execution_id) == parent
    assert [retry.execution_id for retry in registry.list_direct_retries(parent.execution_id)] == [
        "execution-b",
        "execution-c",
    ]


@pytest.mark.parametrize("mutation", ("stage", "checkpoint", "success", "failure"))
def test_open_retry_parent_is_frozen_against_every_mutation(tmp_path: Path, mutation: str) -> None:
    identifiers = iter(("frozen-parent", "retry-child"))
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: next(identifiers),
    )
    parent = registry.create_execution(technical_origin="CLI", requested_variant="technical")
    parent = registry.record_stage_attempt(parent.execution_id, "processing")
    registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
        retry_of_execution_id=parent.execution_id,
    )

    with pytest.raises(InvalidExecutionTransitionError, match="retry parent"):
        if mutation == "stage":
            registry.record_stage_attempt(parent.execution_id, "rendering")
        elif mutation == "checkpoint":
            registry.record_checkpoint(parent.execution_id, "processing")
        elif mutation == "success":
            registry.record_success(parent.execution_id)
        else:
            registry.record_failure(
                parent.execution_id,
                stage="artifact_publication",
                category="WRITE_FAILURE",
                safe_message="Publication failed.",
                controlled_diagnostic="The destination was unavailable.",
            )

    assert registry.get_execution(parent.execution_id) == parent
    assert registry.get_execution(parent.execution_id).outcome is None
    assert registry.get_execution(parent.execution_id).outcome_label == (NO_FINAL_OUTCOME_RECORDED)


def test_failed_retry_parent_remains_identical_after_child_creation(tmp_path: Path) -> None:
    identifiers = iter(("failed-parent", "retry-child"))
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: next(identifiers),
    )
    parent = registry.create_execution(technical_origin="CLI", requested_variant="technical")
    registry.record_stage_attempt(parent.execution_id, "processing")
    failed_parent = registry.record_failure(
        parent.execution_id,
        stage="failure_capture",
        category="PROCESSING_FAILURE",
        safe_message="Processing failed.",
        controlled_diagnostic="The processor returned a controlled error.",
    )

    registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
        retry_of_execution_id=parent.execution_id,
    )

    assert registry.get_execution(parent.execution_id) == failed_parent


def test_missing_retry_parent_is_rejected_without_modifying_existing_executions(
    tmp_path: Path,
) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "rejected-retry",
    )

    with pytest.raises(ExecutionNotFoundError, match="missing-parent"):
        registry.create_execution(
            technical_origin="CLI",
            requested_variant="technical",
            retry_of_execution_id="missing-parent",
        )

    assert registry.list_executions() == ()


def test_execution_id_collision_fails_without_overwriting_the_original(
    tmp_path: Path,
) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "same-id",
    )
    original = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
        declared_initiator="first declared initiator",
    )

    with pytest.raises(ExecutionAlreadyExistsError, match="same-id"):
        registry.create_execution(
            technical_origin="CLI",
            requested_variant="executive",
            declared_initiator="second declared initiator",
        )

    assert registry.get_execution(original.execution_id) == original


def test_execution_id_is_an_opaque_value_not_a_filesystem_path(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "../outside-storage",
    )

    created = registry.create_execution(
        technical_origin="CLI",
        requested_variant="technical",
    )

    assert registry.get_execution("../outside-storage") == created
    assert _only_record_path(archive_root).parent == archive_root / "executions"
    assert not (tmp_path / "outside-storage.json").exists()


def test_general_history_is_a_safe_projection(tmp_path: Path) -> None:
    archive_root = tmp_path / "private-absolute-storage-location"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "safe-summary",
    )
    registry.create_execution(
        technical_origin="CLI",
        requested_variant="executive",
        declared_initiator="SENSITIVE PERSON NAME",
        supplied_identities={"private.deployment": "SENSITIVE INTERNAL VALUE"},
    )

    summaries = registry.list_executions()

    assert len(summaries) == 1
    assert summaries[0].execution_id == "safe-summary"
    serialized_summary = repr(summaries[0])
    assert "SENSITIVE PERSON NAME" not in serialized_summary
    assert "SENSITIVE INTERNAL VALUE" not in serialized_summary
    assert str(archive_root.resolve()) not in serialized_summary


@pytest.mark.parametrize(
    ("field", "unsafe_value"),
    (
        ("technical_origin", "C:\\private\\operator"),
        ("requested_variant", "executive\nclient metadata"),
    ),
)
def test_unsafe_public_creation_labels_are_rejected(
    tmp_path: Path, field: str, unsafe_value: str
) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "unsafe-label",
    )
    values = {"technical_origin": "CLI", "requested_variant": "technical"}
    values[field] = unsafe_value

    with pytest.raises(InvalidExecutionRequestError, match="technical identifier"):
        registry.create_execution(**values)

    assert registry.list_executions() == ()


def test_unsafe_progress_labels_never_reach_the_safe_listing(tmp_path: Path) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "safe-listing",
    )
    execution = registry.create_execution(technical_origin="CLI", requested_variant="technical")

    for unsafe_label in (
        "C:\\private\\workbook.xlsx",
        "metadata\nSENSITIVE VALUE",
        "secret=synthetic-token",
    ):
        with pytest.raises(InvalidExecutionRequestError, match="technical identifier"):
            registry.record_stage_attempt(execution.execution_id, unsafe_label)
        with pytest.raises(InvalidExecutionRequestError, match="technical identifier"):
            registry.record_checkpoint(execution.execution_id, unsafe_label)

    summary = registry.list_executions()[0]
    assert summary.has_attempted_stage is False
    assert summary.completed_checkpoint_count == 0
    assert "private" not in repr(summary)
    assert "SENSITIVE" not in repr(summary)
    assert "synthetic-token" not in repr(summary)


def test_safe_listing_does_not_repeat_arbitrary_valid_technical_labels(
    tmp_path: Path,
) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "canonical-projection",
    )
    execution = registry.create_execution(
        technical_origin="Client_Acme",
        requested_variant="Store_123",
    )
    registry.record_stage_attempt(execution.execution_id, "John_Doe")
    registry.record_checkpoint(execution.execution_id, "John_Doe")

    reopened = registry.get_execution(execution.execution_id)
    assert reopened.technical_origin == "Client_Acme"
    assert reopened.requested_variant == "Store_123"
    assert reopened.last_attempted_stage.stage == "John_Doe"
    assert reopened.checkpoints[0].stage == "John_Doe"

    summary = registry.list_executions()[0]
    assert summary.technical_origin is None
    assert summary.requested_variant is None
    assert summary.has_attempted_stage is True
    assert summary.completed_checkpoint_count == 1
    for sensitive_value in ("Client_Acme", "John_Doe", "Store_123"):
        assert sensitive_value not in repr(summary)
    history_entry = registry.query_execution_history(ExecutionHistoryQuery()).items[0]
    assert history_entry.requested_variant is None
    assert "Store_123" not in repr(history_entry)


def test_corrupt_execution_record_fails_explicitly(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "corrupt",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    _only_record_path(archive_root).write_text("{not-json", encoding="utf-8")

    with pytest.raises(CorruptExecutionRecordError, match="cannot be read"):
        registry.get_execution("corrupt")


def _operator_facts(store: str, assignment_date: date) -> OperatorRequestFacts:
    return OperatorRequestFacts(
        store=store,
        assignment_date=assignment_date,
        responsible_auditor="Auditor sintético",
        prepared_by="Elaborador sintético",
        product_service="People counting demo",
        client=None,
        event_date=None,
        event_start_time=None,
        event_end_time=None,
        event_timezone=None,
        reason=None,
        declared_scope=None,
        task_reference=None,
        reporting_readiness_declared=True,
    )


def test_operator_history_entry_is_an_exact_allowlist_and_preserves_absence(
    tmp_path: Path,
) -> None:
    times = iter(
        (
            datetime(2042, 1, 1, tzinfo=UTC),
            datetime(2042, 1, 2, tzinfo=UTC),
        )
    )
    identifiers = iter(("historical", "operator"))
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: next(identifiers),
        clock=lambda: next(times),
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        retry_of_execution_id="historical",
        operator_request=_operator_facts("Tienda Centro", date(2042, 1, 2)),
    )

    page = registry.query_execution_history(ExecutionHistoryQuery(page=1, limit=20))
    assert tuple(field.name for field in fields(ExecutionHistoryEntry)) == (
        "execution_id",
        "store",
        "assignment_date",
        "created_at",
        "requested_variant",
        "outcome",
        "retry_of_execution_id",
    )
    assert [item.execution_id for item in page.items] == ["operator", "historical"]
    assert page.items[0].store == "Tienda Centro"
    assert page.items[0].assignment_date == date(2042, 1, 2)
    assert page.items[0].retry_of_execution_id == "historical"
    assert page.items[1].store is None
    assert page.items[1].assignment_date is None
    assert page.items[1].outcome is None


def test_operator_history_paginates_newest_first_and_combines_simple_filters(
    tmp_path: Path,
) -> None:
    identifiers = iter(("old", "middle", "new"))
    times = iter(
        (
            datetime(2042, 1, 1, tzinfo=UTC),
            datetime(2042, 1, 2, tzinfo=UTC),
            datetime(2042, 1, 3, tzinfo=UTC),
            datetime(2042, 1, 4, tzinfo=UTC),
            datetime(2042, 1, 5, tzinfo=UTC),
        )
    )
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: next(identifiers),
        clock=lambda: next(times),
    )
    old = registry.create_execution(
        technical_origin="operator_web",
        requested_variant="technical",
        operator_request=_operator_facts("Tienda Norte", date(2042, 1, 1)),
    )
    middle = registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_operator_facts("Tienda Centro", date(2042, 1, 2)),
    )
    new = registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_operator_facts("TIENDA centro sur", date(2042, 1, 3)),
    )
    registry.record_success(middle.execution_id)
    registry.record_failure(
        new.execution_id,
        stage="processing",
        category="SYNTHETIC_FAILURE",
        safe_message="Fallo sintético seguro.",
        controlled_diagnostic="diagnóstico sintético",
    )

    first = registry.query_execution_history(ExecutionHistoryQuery(page=1, limit=2))
    second = registry.query_execution_history(ExecutionHistoryQuery(page=2, limit=2))
    outside = registry.query_execution_history(ExecutionHistoryQuery(page=3, limit=2))
    empty_query = registry.query_execution_history(
        ExecutionHistoryQuery(page=1, limit=20, store_query="   ")
    )
    filtered = registry.query_execution_history(
        ExecutionHistoryQuery(
            page=1,
            limit=20,
            store_query="  tienda CENTRO ",
            outcome=HistoricalOutcomeFilter.CAPTURED_FAILURE,
            requested_variant="executive",
        )
    )
    without_outcome = registry.query_execution_history(
        ExecutionHistoryQuery(
            page=1,
            limit=20,
            outcome=HistoricalOutcomeFilter.WITHOUT_OUTCOME,
        )
    )

    assert [item.execution_id for item in first.items] == ["new", "middle"]
    assert [item.execution_id for item in second.items] == ["old"]
    assert (first.total_items, first.total_pages, first.has_previous, first.has_next) == (
        3,
        2,
        False,
        True,
    )
    assert second.has_previous is True
    assert second.has_next is False
    assert outside.items == ()
    assert outside.has_previous is True
    assert outside.has_next is False
    assert empty_query.items == first.items + second.items
    assert [item.execution_id for item in filtered.items] == ["new"]
    assert [item.execution_id for item in without_outcome.items] == [old.execution_id]


def test_operator_history_localizes_corruption_without_partial_data(
    tmp_path: Path,
) -> None:
    identifiers = iter(("healthy-old", "corrupt", "healthy-new"))
    times = iter(
        (
            datetime(2042, 1, 1, tzinfo=UTC),
            datetime(2042, 1, 2, tzinfo=UTC),
            datetime(2042, 1, 3, tzinfo=UTC),
        )
    )
    archive = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive,
        execution_id_factory=lambda: next(identifiers),
        clock=lambda: next(times),
    )
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="technical",
        operator_request=_operator_facts("Tienda Antigua", date(2042, 1, 1)),
    )
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_operator_facts("SENSITIVE STORE", date(2042, 1, 2)),
    )
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_operator_facts("Tienda Nueva", date(2042, 1, 3)),
    )
    corrupt_path = (
        archive / "executions" / ("id-" + urlsafe_b64encode(b"corrupt").decode("ascii") + ".json")
    )
    corrupt_path.write_text('{"store":"SENSITIVE PARTIAL VALUE"', encoding="utf-8")
    second_corrupt_path = (
        archive
        / "executions"
        / ("id-" + urlsafe_b64encode(b"corrupt-two").decode("ascii") + ".json")
    )
    second_corrupt_path.write_text('{"outcome":"SENSITIVE PARTIAL VALUE"', encoding="utf-8")

    first_page = registry.query_execution_history(ExecutionHistoryQuery(page=1, limit=1))
    second_page = registry.query_execution_history(ExecutionHistoryQuery(page=2, limit=1))
    filtered_page = registry.query_execution_history(
        ExecutionHistoryQuery(
            page=1,
            limit=20,
            store_query="Tienda Nueva",
            outcome=HistoricalOutcomeFilter.WITHOUT_OUTCOME,
            requested_variant="executive",
        )
    )
    store_filtered = registry.query_execution_history(
        ExecutionHistoryQuery(page=1, limit=20, store_query="Tienda Nueva")
    )
    outcome_filtered = registry.query_execution_history(
        ExecutionHistoryQuery(
            page=1,
            limit=20,
            outcome=HistoricalOutcomeFilter.WITHOUT_OUTCOME,
        )
    )
    variant_filtered = registry.query_execution_history(
        ExecutionHistoryQuery(page=1, limit=20, requested_variant="technical")
    )
    zero_matches = registry.query_execution_history(
        ExecutionHistoryQuery(page=1, limit=20, store_query="Tienda Inexistente")
    )

    assert [item.execution_id for item in first_page.items] == ["healthy-new"]
    assert [item.execution_id for item in second_page.items] == ["healthy-old"]
    assert first_page.total_items == 2
    assert first_page.total_pages == 2
    assert [item.execution_id for item in first_page.corrupt_entries] == [
        "corrupt",
        "corrupt-two",
    ]
    assert second_page.corrupt_entries == first_page.corrupt_entries
    assert "SENSITIVE" not in repr(first_page.corrupt_entries)
    assert [item.execution_id for item in filtered_page.items] == ["healthy-new"]
    assert filtered_page.total_items == 1
    assert filtered_page.total_pages == 1
    assert filtered_page.corrupt_entries == first_page.corrupt_entries
    assert [item.execution_id for item in store_filtered.items] == ["healthy-new"]
    assert [item.execution_id for item in outcome_filtered.items] == [
        "healthy-new",
        "healthy-old",
    ]
    assert [item.execution_id for item in variant_filtered.items] == ["healthy-old"]
    for filtered in (store_filtered, outcome_filtered, variant_filtered):
        assert filtered.corrupt_entries == first_page.corrupt_entries
    assert zero_matches.items == ()
    assert zero_matches.total_items == 0
    assert zero_matches.total_pages == 0
    assert zero_matches.corrupt_entries == first_page.corrupt_entries


@pytest.mark.parametrize(
    "query",
    (
        ExecutionHistoryQuery(page=0),
        ExecutionHistoryQuery(limit=0),
        ExecutionHistoryQuery(limit=51),
        ExecutionHistoryQuery(requested_variant="unsupported"),
    ),
)
def test_invalid_operator_history_query_is_rejected(
    tmp_path: Path, query: ExecutionHistoryQuery
) -> None:
    registry = ReportingExecutionRegistry(archive_root=tmp_path / "archive")

    with pytest.raises(InvalidHistoryQueryError):
        registry.query_execution_history(query)


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (("technical_origin", None), ("created_at", "2042-01-02T03:04:00")),
)
def test_invalid_persisted_field_types_fail_explicitly(
    tmp_path: Path, field: str, invalid_value: object
) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "invalid-content",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    record_path = _only_record_path(archive_root)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    document[field] = invalid_value
    record_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptExecutionRecordError, match="invalid content"):
        registry.get_execution("invalid-content")


def test_incoherent_persisted_lifecycle_fails_explicitly(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "invalid-lifecycle",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    record_path = _only_record_path(archive_root)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    document["outcome"] = "success"
    record_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptExecutionRecordError, match="invalid content"):
        registry.get_execution("invalid-lifecycle")


def test_record_identity_must_match_the_requested_execution(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "expected-id",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    record_path = _only_record_path(archive_root)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    document["execution_id"] = "different-id"
    record_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptExecutionRecordError, match="identity does not match"):
        registry.get_execution("expected-id")


def test_execution_record_without_contract_identity_is_rejected(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "missing-contract",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    record_path = _only_record_path(archive_root)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    del document["execution_contract_identity"]
    record_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(MissingExecutionContractError, match="no contract identity"):
        registry.get_execution("missing-contract")


def test_execution_record_with_unsupported_contract_identity_is_rejected(
    tmp_path: Path,
) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "unsupported-contract",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    record_path = _only_record_path(archive_root)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    document["execution_contract_identity"] = "external.record/2042"
    record_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(UnsupportedExecutionContractError, match="unsupported contract"):
        registry.get_execution("unsupported-contract")


def test_raw_traceback_is_rejected_without_finalizing_the_execution(tmp_path: Path) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "controlled-diagnostic",
    )
    execution = registry.create_execution(technical_origin="CLI", requested_variant="technical")
    registry.record_stage_attempt(execution.execution_id, "rendering")

    with pytest.raises(InvalidExecutionRequestError, match="controlled diagnostic"):
        registry.record_failure(
            execution.execution_id,
            stage="rendering",
            category="RENDER_FAILURE",
            safe_message="No fue posible renderizar.",
            controlled_diagnostic="Traceback (most recent call last):\nsecret",
        )

    assert registry.get_execution(execution.execution_id).outcome is None


@pytest.mark.parametrize(
    "unsafe_diagnostic",
    (
        "Stack trace: worker failed",
        "Failure at C:\\private\\workbook.xlsx",
        "Failure reading /home/operator/workbook.xlsx",
        "api_key=synthetic-secret-value",
        "access_token=synthetic-access-token",
        "token=synthetic-token-value",
        "client_secret=synthetic-secret-value",
        "password=synthetic-password",
        "secret=synthetic-secret",
        "Authorization: Bearer synthetic-token",
        "Bearer synthetic-standalone-token",
        "RuntimeError: synthetic external exception",
        "RuntimeError: failed\n  at worker.run(worker.py:10)",
    ),
)
def test_evidently_unsafe_diagnostic_is_rejected(tmp_path: Path, unsafe_diagnostic: str) -> None:
    registry = ReportingExecutionRegistry(
        archive_root=tmp_path / "archive",
        execution_id_factory=lambda: "unsafe-diagnostic",
    )
    execution = registry.create_execution(technical_origin="CLI", requested_variant="technical")

    with pytest.raises(InvalidExecutionRequestError, match="controlled diagnostic"):
        registry.record_failure(
            execution.execution_id,
            stage="failure_capture",
            category="PROCESSING_FAILURE",
            safe_message="Processing failed.",
            controlled_diagnostic=unsafe_diagnostic,
        )

    assert registry.get_execution(execution.execution_id).outcome is None


def test_persisted_raw_traceback_is_rejected_as_corrupt(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    registry = ReportingExecutionRegistry(
        archive_root=archive_root,
        execution_id_factory=lambda: "persisted-runtime-dump",
    )
    execution = registry.create_execution(technical_origin="CLI", requested_variant="technical")
    registry.record_stage_attempt(execution.execution_id, "rendering")
    registry.record_failure(
        execution.execution_id,
        stage="rendering",
        category="RENDER_FAILURE",
        safe_message="No fue posible renderizar.",
        controlled_diagnostic="El renderer devolvió un error controlado.",
    )
    record_path = _only_record_path(archive_root)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    document["failure"]["controlled_diagnostic"] = "Traceback (most recent call last):\nsecret"
    record_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptExecutionRecordError, match="invalid content"):
        registry.get_execution(execution.execution_id)
