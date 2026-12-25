import ast
import hashlib
import inspect
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

import audit_system.reporting_processing as reporting_processing_module
from audit_system.completed_audit_report import extract_completed_audit
from audit_system.reporting_execution import ExecutionOutcome, ReportingExecutionRegistry
from audit_system.reporting_metadata import METADATA_TRANSFORMATION_ID
from audit_system.reporting_processing import (
    PROCESSING_IMPLEMENTATION_ID,
    CorruptProcessingEvidenceError,
    ReportingProcessingPipeline,
)
from audit_system.structured_audit_result import COMPLETED_AUDIT_RESULT_CONTRACT_ID
from tests.test_completed_audit_report import _build_completed_audit


def _pipeline(tmp_path: Path, **overrides) -> ReportingProcessingPipeline:
    if "extractor" in overrides and "processing_implementation_identity" not in overrides:
        overrides["processing_implementation_identity"] = "synthetic.processing/1"
    if "metadata_transformer" in overrides and "metadata_transformation_identity" not in overrides:
        overrides["metadata_transformation_identity"] = "synthetic.metadata-transformation/1"
    return ReportingProcessingPipeline(
        storage_root=tmp_path / "operational-storage",
        execution_id_factory=lambda: "execution-v3",
        clock=lambda: datetime(2042, 1, 2, tzinfo=UTC),
        **overrides,
    )


def _sidecar_path(tmp_path: Path, execution_id: str = "execution-v3") -> Path:
    processing_root = tmp_path / "operational-storage" / "processing-evidence"
    return next(
        path
        for path in processing_root.glob("id-*/evidence.json")
        if _read_sidecar(path)["execution_id"] == execution_id
    )


def _read_sidecar(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_sidecar(path: Path, document: dict[str, object]) -> None:
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def _create_symlink(link: Path, target: Path, *, is_directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are not available on this platform: {error}")


def _execution_record_path(tmp_path: Path, execution_id: str = "execution-v3") -> Path:
    executions = tmp_path / "operational-storage" / "executions"
    return next(
        path
        for path in executions.glob("*.json")
        if json.loads(path.read_text(encoding="utf-8"))["execution_id"] == execution_id
    )


def _execute(pipeline: ReportingProcessingPipeline, workbook: Path, **overrides):
    return pipeline.execute(
        workbook_reference=workbook,
        requested_variant="executive",
        technical_origin="CLI",
        **overrides,
    )


def test_execution_exists_before_missing_workbook_is_inspected(tmp_path: Path) -> None:
    pipeline = _pipeline(tmp_path)

    completed = _execute(pipeline, tmp_path / "sensitive-name.xlsx")

    assert completed.execution.execution_id == "execution-v3"
    assert completed.execution.last_attempted_stage.stage == "workbook_preservation"
    assert completed.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert completed.execution.failure.category == "WORKBOOK_NOT_FOUND"
    assert completed.evidence.workbook is None
    assert "sensitive-name" not in completed.execution.failure.safe_message
    assert pipeline.reopen("execution-v3") == completed


def test_execution_created_hook_receives_core_id_once_before_processing(tmp_path: Path) -> None:
    pipeline = _pipeline(tmp_path)
    notifications: list[tuple[str, object]] = []

    def execution_created(execution_id: str) -> None:
        durable = ReportingExecutionRegistry(
            archive_root=tmp_path / "operational-storage"
        ).get_execution(execution_id)
        assert not (tmp_path / "operational-storage" / "processing-evidence").exists()
        notifications.append((execution_id, durable.last_attempted_stage))

    completed = _execute(
        pipeline,
        tmp_path / "missing.xlsx",
        metadata_document={"tienda": "Tienda"},
        on_execution_created=execution_created,
    )

    assert notifications == [("execution-v3", None)]
    assert completed.execution.execution_id == "execution-v3"
    assert completed.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE


def test_execution_created_hook_failure_does_not_start_processing(tmp_path: Path) -> None:
    pipeline = _pipeline(tmp_path)

    with pytest.raises(RuntimeError, match="web handshake failed"):
        _execute(
            pipeline,
            tmp_path / "missing.xlsx",
            on_execution_created=lambda _execution_id: (_ for _ in ()).throw(
                RuntimeError("web handshake failed")
            ),
        )

    durable = ReportingExecutionRegistry(
        archive_root=tmp_path / "operational-storage"
    ).get_execution("execution-v3")
    assert durable.last_attempted_stage is None
    assert durable.outcome is None
    assert not (tmp_path / "operational-storage" / "processing-evidence").exists()


def test_metadata_reference_and_document_are_rejected_before_execution(tmp_path: Path) -> None:
    pipeline = _pipeline(tmp_path)

    with pytest.raises(ValueError, match="mutually exclusive"):
        _execute(
            pipeline,
            tmp_path / "audit.xlsx",
            metadata_reference=tmp_path / "metadata.json",
            metadata_document={"tienda": "Tienda"},
        )

    assert (
        ReportingExecutionRegistry(archive_root=tmp_path / "operational-storage").list_executions()
        == ()
    )


def test_success_preserves_inputs_and_extracts_only_the_historical_copy(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "synthetic-metadata.json"
    metadata.write_text(
        json.dumps(
            {
                " Clíente ": "  Synthetic <client>  ",
                "tienda": "   ",
                "periodo": 2042,
                "motivo": None,
                "auditor": "Synthetic auditor",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    original_workbook = workbook.read_bytes()
    original_metadata = metadata.read_bytes()
    extracted_paths: list[Path] = []

    def extractor(path: Path):
        extracted_paths.append(path)
        assert path != workbook
        return extract_completed_audit(path, extracted_at=datetime(2042, 1, 2, tzinfo=UTC))

    pipeline = _pipeline(
        tmp_path,
        extractor=extractor,
        processing_implementation_identity="synthetic.extractor-wrapper/7",
    )
    completed = _execute(
        pipeline,
        workbook,
        metadata_reference=metadata,
        declared_initiator="synthetic-initiator",
        supplied_identities={"caller_component": "synthetic-caller/7"},
    )

    assert completed.execution.outcome is None
    assert [item.stage for item in completed.execution.checkpoints] == [
        "workbook_preservation",
        "metadata_interpretation",
        "structured_result_registration",
    ]
    assert completed.workbook_path.read_bytes() == original_workbook
    assert completed.evidence.workbook.sha256 == hashlib.sha256(original_workbook).hexdigest()
    assert workbook.read_bytes() == original_workbook
    assert extracted_paths == [completed.workbook_path]
    assert completed.metadata_source_path.read_bytes() == original_metadata
    assert (
        completed.evidence.metadata_source.sha256 == hashlib.sha256(original_metadata).hexdigest()
    )
    assert completed.evidence.effective_metadata == {
        "auditor": "Synthetic auditor",
        "cliente": "Synthetic <client>",
        "periodo": "2042",
    }
    assert completed.evidence.effective_metadata != json.loads(original_metadata)
    assert completed.evidence.input_contract_evaluation_performed is False
    assert completed.evidence.business_approval_asserted is False
    assert completed.structured_result.contract_identity == COMPLETED_AUDIT_RESULT_CONTRACT_ID
    assert (
        completed.structured_result.provenance.source_sha256 == completed.evidence.workbook.sha256
    )

    identities = {item.name: item.value for item in completed.execution.supplied_identities}
    assert identities == {
        "caller_component": "synthetic-caller/7",
        "metadata_transformation": METADATA_TRANSFORMATION_ID,
        "processing_implementation": "synthetic.extractor-wrapper/7",
        "structured_result_contract": COMPLETED_AUDIT_RESULT_CONTRACT_ID,
    }
    assert not any("renderer" in name for name in identities)
    assert not ({"unknown", "current", "default"} & set(identities.values()))


def test_default_components_record_their_real_default_identities(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    completed = _execute(_pipeline(tmp_path), workbook)
    identities = {item.name: item.value for item in completed.execution.supplied_identities}

    assert identities["processing_implementation"] == PROCESSING_IMPLEMENTATION_ID
    assert identities["metadata_transformation"] == METADATA_TRANSFORMATION_ID


def test_alternative_components_record_their_explicit_identities(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def extractor(path: Path):
        return extract_completed_audit(path, extracted_at=datetime(2042, 1, 2, tzinfo=UTC))

    def transform(_document):
        return {}

    completed = _execute(
        _pipeline(
            tmp_path,
            extractor=extractor,
            processing_implementation_identity="synthetic.processing.explicit/4",
            metadata_transformer=transform,
            metadata_transformation_identity="synthetic.metadata.explicit/5",
        ),
        workbook,
    )
    identities = {item.name: item.value for item in completed.execution.supplied_identities}

    assert identities["processing_implementation"] == "synthetic.processing.explicit/4"
    assert identities["metadata_transformation"] == "synthetic.metadata.explicit/5"


@pytest.mark.parametrize("component", ["extractor", "metadata_transformer"])
def test_alternative_component_without_identity_is_rejected_before_execution(
    tmp_path: Path, component: str
) -> None:
    def dependency(*_args, **_kwargs):
        return {}

    arguments = {component: dependency}
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = ReportingProcessingPipeline(
        storage_root=tmp_path / "operational-storage",
        execution_id_factory=lambda: "must-not-exist",
        **arguments,
    )

    with pytest.raises(ValueError, match="identity"):
        pipeline.execute(
            workbook_reference=workbook,
            requested_variant="executive",
            technical_origin="CLI",
        )

    assert not (tmp_path / "operational-storage" / "executions").exists()


def test_absent_metadata_is_an_explicit_successful_boundary(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    completed = _execute(_pipeline(tmp_path), workbook)

    assert completed.evidence.metadata_was_supplied is False
    assert completed.evidence.metadata_source is None
    assert completed.evidence.effective_metadata == {}
    assert completed.metadata_source_path is None
    assert completed.execution.outcome is None


def test_absent_and_supplied_empty_metadata_remain_distinct_after_reopen(tmp_path: Path) -> None:
    absent_root = tmp_path / "absent"
    empty_root = tmp_path / "empty"
    absent_root.mkdir()
    empty_root.mkdir()
    absent_workbook = _build_completed_audit(absent_root / "synthetic-audit.xlsx")
    empty_workbook = _build_completed_audit(empty_root / "synthetic-audit.xlsx")
    empty_metadata = empty_root / "metadata.json"
    empty_metadata.write_text("{}", encoding="utf-8")

    absent = _execute(_pipeline(absent_root), absent_workbook)
    supplied_empty = _execute(
        _pipeline(empty_root), empty_workbook, metadata_reference=empty_metadata
    )

    assert absent.evidence.metadata_was_supplied is False
    assert absent.evidence.metadata_source is None
    assert absent.evidence.effective_metadata == {}
    assert supplied_empty.evidence.metadata_was_supplied is True
    assert supplied_empty.evidence.metadata_source is not None
    assert supplied_empty.evidence.effective_metadata == {}
    assert _pipeline(absent_root).reopen("execution-v3").evidence == absent.evidence
    assert _pipeline(empty_root).reopen("execution-v3").evidence == supplied_empty.evidence


def test_missing_supplied_metadata_fails_after_workbook_checkpoint(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    completed = _execute(
        _pipeline(tmp_path),
        workbook,
        metadata_reference=tmp_path / "missing-metadata.json",
    )

    assert [item.stage for item in completed.execution.checkpoints] == ["workbook_preservation"]
    assert completed.execution.failure.category == "METADATA_NOT_FOUND"
    assert completed.evidence.metadata_was_supplied is True
    assert completed.evidence.metadata_source is None


def test_hash_failure_is_captured_without_claiming_workbook_evidence(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def failing_hash(_path: Path) -> str:
        raise OSError("private hash detail")

    completed = _execute(_pipeline(tmp_path, file_hasher=failing_hash), workbook)

    assert completed.execution.failure.category == "WORKBOOK_HASH_FAILURE"
    assert completed.evidence.workbook is None
    assert completed.execution.checkpoints == ()


@pytest.mark.parametrize(
    "supplied_identities",
    [
        {"renderer_implementation": "synthetic-renderer/1"},
        {"processing_catalog": "unknown"},
        {"processing_catalog": "current"},
        {"processing_catalog": "default"},
    ],
)
def test_disallowed_identity_is_rejected_before_execution_creation(
    tmp_path: Path, supplied_identities: dict[str, str]
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)

    with pytest.raises(ValueError):
        _execute(pipeline, workbook, supplied_identities=supplied_identities)

    assert pipeline.list_executions() == ()


@pytest.mark.parametrize("placeholder", ["unknown", "current", "default"])
def test_alternative_component_identity_cannot_be_a_placeholder(
    tmp_path: Path, placeholder: str
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = ReportingProcessingPipeline(
        storage_root=tmp_path / "operational-storage",
        extractor=lambda _path: None,
        processing_implementation_identity=placeholder,
    )

    with pytest.raises(ValueError, match="Placeholder"):
        pipeline.execute(
            workbook_reference=workbook,
            requested_variant="executive",
            technical_origin="CLI",
        )

    assert pipeline.list_executions() == ()


@pytest.mark.parametrize(
    ("contents", "category"),
    [
        (b"\xff\xfe", "METADATA_NOT_UTF8"),
        (b"{malformed", "METADATA_INVALID_JSON"),
        (b'["not", "an", "object"]', "METADATA_TOP_LEVEL_INVALID"),
    ],
)
def test_invalid_metadata_keeps_workbook_checkpoint_and_source(
    tmp_path: Path, contents: bytes, category: str
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "synthetic-metadata.json"
    metadata.write_bytes(contents)
    extractor_calls = 0

    def extractor(_path: Path):
        nonlocal extractor_calls
        extractor_calls += 1
        raise AssertionError("extractor must not run")

    completed = _execute(
        _pipeline(tmp_path, extractor=extractor),
        workbook,
        metadata_reference=metadata,
    )

    assert [item.stage for item in completed.execution.checkpoints] == ["workbook_preservation"]
    assert completed.execution.failure.category == category
    assert completed.evidence.metadata_source is not None
    assert completed.evidence.effective_metadata is None
    assert extractor_calls == 0


def test_effective_metadata_is_calculated_once_and_reopen_is_read_only(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "synthetic-metadata.json"
    metadata.write_text('{"cliente": "first"}', encoding="utf-8")
    transformations = 0

    def transform(document):
        nonlocal transformations
        transformations += 1
        return {"cliente": str(document["cliente"])}

    first = _execute(
        _pipeline(tmp_path, metadata_transformer=transform),
        workbook,
        metadata_reference=metadata,
    )
    metadata.write_text('{"cliente": "changed"}', encoding="utf-8")
    workbook.unlink()
    metadata.unlink()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("processing dependency must not run during reopen")

    reopened = ReportingProcessingPipeline(
        storage_root=tmp_path / "operational-storage",
        extractor=forbidden,
        metadata_transformer=forbidden,
        result_adapter=forbidden,
    ).reopen("execution-v3")

    assert transformations == 1
    assert reopened == first
    assert reopened.evidence.effective_metadata == {"cliente": "first"}


def test_extractor_failure_keeps_both_input_checkpoints(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def failing_extractor(_path: Path):
        raise RuntimeError("private runtime detail")

    completed = _execute(_pipeline(tmp_path, extractor=failing_extractor), workbook)

    assert [item.stage for item in completed.execution.checkpoints] == [
        "workbook_preservation",
        "metadata_interpretation",
    ]
    assert completed.execution.failure.category == "EXTRACTION_FAILURE"
    assert "private runtime detail" not in completed.execution.failure.controlled_diagnostic
    assert completed.evidence.structured_result_reference is None


def test_result_persistence_failure_does_not_claim_result_checkpoint(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def failing_writer(_record, _destination):
        raise OSError("private persistence detail")

    completed = _execute(_pipeline(tmp_path, result_writer=failing_writer), workbook)

    assert [item.stage for item in completed.execution.checkpoints] == [
        "workbook_preservation",
        "metadata_interpretation",
    ]
    assert completed.execution.failure.category == "RESULT_PERSISTENCE_FAILURE"
    assert completed.evidence.structured_result_reference is None


def test_result_construction_failure_is_distinct_from_extraction(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def failing_adapter(_report):
        raise ValueError("private adapter detail")

    completed = _execute(_pipeline(tmp_path, result_adapter=failing_adapter), workbook)

    assert completed.execution.failure.category == "RESULT_CONSTRUCTION_FAILURE"
    assert [item.stage for item in completed.execution.checkpoints] == [
        "workbook_preservation",
        "metadata_interpretation",
    ]
    assert completed.evidence.structured_result_reference is None


def test_general_listing_does_not_expose_processing_evidence(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "sensitive-workbook-name.xlsx")
    metadata = tmp_path / "sensitive-metadata-name.json"
    metadata.write_text('{"cliente": "SENSITIVE CLIENT"}', encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook, metadata_reference=metadata)

    listing = pipeline.list_executions()
    serialized = repr(listing)

    assert len(listing) == 1
    assert "sensitive-workbook" not in serialized
    assert "sensitive-metadata" not in serialized
    assert "SENSITIVE CLIENT" not in serialized
    assert str(tmp_path) not in serialized


def test_reopen_verifies_preserved_workbook_hash(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    completed = _execute(pipeline, workbook)
    completed.workbook_path.write_bytes(b"tampered synthetic bytes")

    with pytest.raises(CorruptProcessingEvidenceError, match="SHA-256"):
        pipeline.reopen("execution-v3")


def test_execution_is_durable_when_workbook_io_is_first_attempted(
    tmp_path: Path, monkeypatch
) -> None:
    pipeline = _pipeline(tmp_path)
    missing = tmp_path / "missing.xlsx"
    original_open = Path.open

    def observed_open(path: Path, *args, **kwargs):
        if path == missing:
            durable = ReportingExecutionRegistry(
                archive_root=tmp_path / "operational-storage"
            ).get_execution("execution-v3")
            assert durable.execution_id == "execution-v3"
            raise FileNotFoundError
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observed_open)

    completed = _execute(pipeline, missing)

    assert completed.execution.failure.category == "WORKBOOK_NOT_FOUND"


def test_v3_has_no_renderer_dependency() -> None:
    tree = ast.parse(inspect.getsource(reporting_processing_module))
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }

    assert "audit_system.completed_audit_html" not in imported_modules
    assert "audit_system.executive_report_html" not in imported_modules


def test_initial_sidecar_failure_returns_reopenable_v1_execution(
    tmp_path: Path, monkeypatch
) -> None:
    pipeline = _pipeline(tmp_path)
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def fail_initial_sidecar(_evidence):
        raise OSError("synthetic sidecar failure")

    monkeypatch.setattr(pipeline, "_write_new_evidence", fail_initial_sidecar)

    failed = _execute(pipeline, workbook)
    reopened = ReportingProcessingPipeline(storage_root=tmp_path / "operational-storage").reopen(
        "execution-v3"
    )

    assert failed.execution.failure.category == "PROCESSING_EVIDENCE_INITIALIZATION_FAILURE"
    assert failed.evidence is None
    assert reopened == failed
    assert not tuple(
        (tmp_path / "operational-storage" / "processing-evidence").glob("id-*/evidence.json")
    )


@pytest.mark.parametrize(
    ("failed_stage", "expected_checkpoints"),
    [
        ("workbook_preservation", []),
        ("metadata_interpretation", ["workbook_preservation"]),
        (
            "structured_result_registration",
            ["workbook_preservation", "metadata_interpretation"],
        ),
    ],
)
def test_checkpoint_failure_preserves_partial_evidence_with_honest_category(
    tmp_path: Path, monkeypatch, failed_stage: str, expected_checkpoints: list[str]
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text('{"cliente": "synthetic"}', encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    original_checkpoint = pipeline._registry.record_checkpoint

    def record_checkpoint(execution_id: str, stage: str, **kwargs):
        if stage == failed_stage:
            raise OSError("synthetic checkpoint failure")
        return original_checkpoint(execution_id, stage, **kwargs)

    monkeypatch.setattr(pipeline._registry, "record_checkpoint", record_checkpoint)

    failed = _execute(pipeline, workbook, metadata_reference=metadata)

    assert failed.execution.failure.category == "LIFECYCLE_REGISTRATION_FAILURE"
    assert [item.stage for item in failed.execution.checkpoints] == expected_checkpoints
    assert failed.evidence.workbook is not None
    if failed_stage != "workbook_preservation":
        assert failed.evidence.effective_metadata == {"cliente": "synthetic"}
    if failed_stage == "structured_result_registration":
        assert failed.evidence.structured_result_reference is not None
        assert (
            tmp_path / "operational-storage" / failed.evidence.structured_result_reference
        ).is_file()
        assert failed.structured_result is None


def test_v2_orphan_is_not_adopted_when_sidecar_reference_write_fails(
    tmp_path: Path, monkeypatch
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    original_write = pipeline._write_evidence

    def fail_result_reference(evidence):
        if evidence.structured_result_reference is not None:
            raise OSError("synthetic sidecar registration failure")
        original_write(evidence)

    monkeypatch.setattr(pipeline, "_write_evidence", fail_result_reference)

    failed = _execute(pipeline, workbook)

    assert failed.execution.failure.category == "PROCESSING_EVIDENCE_REGISTRATION_FAILURE"
    assert "structured_result_registration" not in {
        item.stage for item in failed.execution.checkpoints
    }
    assert failed.evidence.structured_result_reference is None
    assert failed.structured_result is None
    assert next(
        (tmp_path / "operational-storage").glob("processing-evidence/id-*/structured-result.json")
    ).is_file()


def test_result_reference_persisted_before_sidecar_error_remains_partial(
    tmp_path: Path, monkeypatch
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    original_write = pipeline._write_evidence

    def write_then_fail(evidence):
        original_write(evidence)
        if evidence.structured_result_reference is not None:
            raise OSError("synthetic late sidecar failure")

    monkeypatch.setattr(pipeline, "_write_evidence", write_then_fail)

    failed = _execute(pipeline, workbook)

    assert failed.execution.failure.category == "PROCESSING_EVIDENCE_REGISTRATION_FAILURE"
    assert failed.evidence.structured_result_reference is not None
    assert failed.structured_result is None


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        ("execution_id", "identity"),
        ("workbook_hash", "SHA-256"),
        ("metadata_hash", "SHA-256"),
        ("contract_flag", "contract"),
        ("approval_flag", "approval"),
        ("missing_checkpoint_workbook", "checkpoint"),
        ("missing_checkpoint_metadata", "checkpoint"),
        ("missing_checkpoint_result", "checkpoint"),
    ],
)
def test_reopen_rejects_corrupt_or_contradictory_sidecar(
    tmp_path: Path, mutation: str, expected_message: str
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text('{"cliente": "synthetic"}', encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook, metadata_reference=metadata)
    sidecar_path = _sidecar_path(tmp_path)
    sidecar = _read_sidecar(sidecar_path)

    if mutation == "execution_id":
        sidecar["execution_id"] = "another-execution"
    elif mutation == "workbook_hash":
        sidecar["workbook"]["sha256"] = "0" * 64
    elif mutation == "metadata_hash":
        sidecar["metadata_source"]["sha256"] = "0" * 64
    elif mutation == "contract_flag":
        sidecar["input_contract_evaluation_performed"] = True
    elif mutation == "approval_flag":
        sidecar["business_approval_asserted"] = True
    elif mutation == "missing_checkpoint_workbook":
        sidecar["workbook"] = None
    elif mutation == "missing_checkpoint_metadata":
        sidecar["effective_metadata"] = None
    else:
        sidecar["structured_result_reference"] = None
    _write_sidecar(sidecar_path, sidecar)

    with pytest.raises(CorruptProcessingEvidenceError, match=expected_message):
        pipeline.reopen("execution-v3")


@pytest.mark.parametrize("reference_kind", ["workbook", "metadata_source", "result"])
def test_reopen_rejects_references_to_another_execution(
    tmp_path: Path, reference_kind: str
) -> None:
    storage_root = tmp_path / "operational-storage"
    workbook_a = _build_completed_audit(tmp_path / "a.xlsx")
    workbook_b = _build_completed_audit(tmp_path / "b.xlsx")
    metadata_a = tmp_path / "a.json"
    metadata_b = tmp_path / "b.json"
    metadata_a.write_text("{}", encoding="utf-8")
    metadata_b.write_text("{}", encoding="utf-8")
    pipeline_a = ReportingProcessingPipeline(
        storage_root=storage_root, execution_id_factory=lambda: "execution-a"
    )
    pipeline_b = ReportingProcessingPipeline(
        storage_root=storage_root, execution_id_factory=lambda: "execution-b"
    )
    pipeline_a.execute(
        workbook_reference=workbook_a,
        metadata_reference=metadata_a,
        requested_variant="executive",
        technical_origin="CLI",
    )
    pipeline_b.execute(
        workbook_reference=workbook_b,
        metadata_reference=metadata_b,
        requested_variant="executive",
        technical_origin="CLI",
    )
    sidecar_a_path = _sidecar_path(tmp_path, "execution-a")
    sidecar_a = _read_sidecar(sidecar_a_path)
    sidecar_b = _read_sidecar(_sidecar_path(tmp_path, "execution-b"))

    if reference_kind == "result":
        sidecar_a["structured_result_reference"] = sidecar_b["structured_result_reference"]
    else:
        sidecar_a[reference_kind]["reference"] = sidecar_b[reference_kind]["reference"]
    _write_sidecar(sidecar_a_path, sidecar_a)

    with pytest.raises(CorruptProcessingEvidenceError, match="namespace"):
        pipeline_a.reopen("execution-a")


@pytest.mark.parametrize("reference_kind", ["workbook", "metadata_source", "result"])
def test_reopen_rejects_reference_traversal(tmp_path: Path, reference_kind: str) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text("{}", encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook, metadata_reference=metadata)
    sidecar_path = _sidecar_path(tmp_path)
    sidecar = _read_sidecar(sidecar_path)

    if reference_kind == "result":
        sidecar["structured_result_reference"] = "../structured-result.json"
    else:
        sidecar[reference_kind]["reference"] = "../source.bin"
    _write_sidecar(sidecar_path, sidecar)

    with pytest.raises(CorruptProcessingEvidenceError, match="namespace"):
        pipeline.reopen("execution-v3")


def test_reopen_rejects_individual_artifact_symlink_outside_storage(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    completed = _execute(pipeline, workbook)
    preserved = completed.workbook_path
    outside = tmp_path / "outside-workbook.xlsx"
    shutil.copyfile(preserved, outside)
    preserved.unlink()
    _create_symlink(preserved, outside, is_directory=False)

    with pytest.raises(CorruptProcessingEvidenceError, match="namespace"):
        pipeline.reopen("execution-v3")


def test_reopen_accepts_normal_namespace_and_internal_references(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text("{}", encoding="utf-8")
    completed = _execute(_pipeline(tmp_path), workbook, metadata_reference=metadata)

    reopened = ReportingProcessingPipeline(storage_root=tmp_path / "operational-storage").reopen(
        "execution-v3"
    )

    assert reopened == completed
    assert reopened.workbook_path.is_file()
    assert reopened.metadata_source_path.is_file()
    assert reopened.structured_result is not None


def test_reopen_rejects_execution_namespace_symlink_outside_storage(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook)
    execution_directory = _sidecar_path(tmp_path).parent
    outside = tmp_path / "outside-execution-namespace"
    shutil.move(execution_directory, outside)
    _create_symlink(execution_directory, outside, is_directory=True)

    with pytest.raises(CorruptProcessingEvidenceError, match="namespace"):
        pipeline.reopen("execution-v3")


def test_reopen_rejects_execution_namespace_symlink_to_another_execution(
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "operational-storage"
    workbook_a = _build_completed_audit(tmp_path / "a.xlsx")
    workbook_b = _build_completed_audit(tmp_path / "b.xlsx")
    pipeline_a = ReportingProcessingPipeline(
        storage_root=storage_root, execution_id_factory=lambda: "execution-a"
    )
    pipeline_b = ReportingProcessingPipeline(
        storage_root=storage_root, execution_id_factory=lambda: "execution-b"
    )
    pipeline_a.execute(
        workbook_reference=workbook_a,
        requested_variant="executive",
        technical_origin="CLI",
    )
    pipeline_b.execute(
        workbook_reference=workbook_b,
        requested_variant="executive",
        technical_origin="CLI",
    )
    execution_a_directory = _sidecar_path(tmp_path, "execution-a").parent
    execution_b_directory = _sidecar_path(tmp_path, "execution-b").parent
    shutil.rmtree(execution_a_directory)
    _create_symlink(execution_a_directory, execution_b_directory, is_directory=True)

    with pytest.raises(CorruptProcessingEvidenceError, match="namespace"):
        pipeline_a.reopen("execution-a")


def test_reopen_rejects_v2_incompatible_with_preserved_workbook(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    completed = _execute(pipeline, workbook)
    result_path = tmp_path / "operational-storage" / completed.evidence.structured_result_reference
    document = json.loads(result_path.read_text(encoding="utf-8"))
    document["provenance"]["source_sha256"] = "0" * 64
    result_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="provenance"):
        pipeline.reopen("execution-v3")


def test_reopen_rejects_missing_required_v1_component_identity(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["supplied_identities"] = [
        identity
        for identity in record["supplied_identities"]
        if identity["name"] != "processing_implementation"
    ]
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="identity"):
        pipeline.reopen("execution-v3")


@pytest.mark.parametrize("identity_name", ["processing_implementation", "metadata_transformation"])
def test_reopen_rejects_changed_v1_component_identity(tmp_path: Path, identity_name: str) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    identity = next(item for item in record["supplied_identities"] if item["name"] == identity_name)
    identity["value"] = "synthetic.changed-identity/9"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="identities"):
        pipeline.reopen("execution-v3")


def test_reopen_rejects_attempted_stage_beyond_next_frontier(tmp_path: Path) -> None:
    missing = tmp_path / "missing.xlsx"
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, missing)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["last_attempted_stage"]["stage"] = "structured_result_registration"
    record["failure"]["stage"] = "structured_result_registration"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="skips"):
        pipeline.reopen("execution-v3")


def test_reopen_rejects_partial_evidence_that_skips_a_checkpoint_frontier(
    tmp_path: Path,
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["checkpoints"] = record["checkpoints"][:1]
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="skips"):
        pipeline.reopen("execution-v3")


def test_missing_sidecar_is_only_allowed_for_its_initialization_failure(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook)
    _sidecar_path(tmp_path).unlink()

    with pytest.raises(CorruptProcessingEvidenceError, match="missing"):
        pipeline.reopen("execution-v3")


@pytest.mark.parametrize(
    ("attempted_stage", "checkpoint", "failure_category"),
    [
        ("metadata_interpretation", False, "PROCESSING_EVIDENCE_INITIALIZATION_FAILURE"),
        (None, False, "PROCESSING_EVIDENCE_INITIALIZATION_FAILURE"),
        ("workbook_preservation", True, "PROCESSING_EVIDENCE_INITIALIZATION_FAILURE"),
        ("workbook_preservation", False, "WORKBOOK_PRESERVATION_FAILURE"),
    ],
)
def test_missing_initial_sidecar_rejects_every_near_miss_state(
    tmp_path: Path,
    monkeypatch,
    attempted_stage: str | None,
    checkpoint: bool,
    failure_category: str,
) -> None:
    pipeline = _pipeline(tmp_path)
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")

    def fail_initial_sidecar(_evidence):
        raise OSError("synthetic sidecar failure")

    monkeypatch.setattr(pipeline, "_write_new_evidence", fail_initial_sidecar)
    _execute(pipeline, workbook)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["last_attempted_stage"] = (
        None
        if attempted_stage is None
        else {**record["last_attempted_stage"], "stage": attempted_stage}
    )
    if checkpoint:
        record["checkpoints"] = [
            {
                "stage": "workbook_preservation",
                "recorded_at": "2042-01-02T00:00:00+00:00",
            }
        ]
    record["failure"]["category"] = failure_category
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="missing"):
        pipeline.reopen("execution-v3")


def test_reopen_rejects_metadata_source_ahead_of_workbook_stage(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text("{}", encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook, metadata_reference=metadata)
    sidecar_path = _sidecar_path(tmp_path)
    sidecar = _read_sidecar(sidecar_path)
    sidecar["effective_metadata"] = None
    sidecar["structured_result_reference"] = None
    _write_sidecar(sidecar_path, sidecar)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["checkpoints"] = []
    record["last_attempted_stage"]["stage"] = "workbook_preservation"
    record["outcome"] = None
    record["failure"] = None
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="metadata source"):
        pipeline.reopen("execution-v3")


def test_reopen_accepts_partial_metadata_source_during_metadata_stage(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text("not-json", encoding="utf-8")
    pipeline = _pipeline(tmp_path)

    failed = _execute(pipeline, workbook, metadata_reference=metadata)
    reopened = pipeline.reopen("execution-v3")

    assert failed.execution.failure.category == "METADATA_INVALID_JSON"
    assert failed.evidence.metadata_source is not None
    assert failed.evidence.effective_metadata is None
    assert reopened == failed


@pytest.mark.parametrize(
    "impossible_category",
    [
        "METADATA_PRESERVATION_FAILURE",
        "METADATA_HASH_FAILURE",
        "LIFECYCLE_REGISTRATION_FAILURE",
        "RESULT_PERSISTENCE_FAILURE",
    ],
)
def test_reopen_rejects_impossible_failure_for_source_only_metadata_evidence(
    tmp_path: Path, impossible_category: str
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text("not-json", encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    _execute(pipeline, workbook, metadata_reference=metadata)
    record_path = _execution_record_path(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["failure"]["category"] = impossible_category
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(CorruptProcessingEvidenceError, match="partial metadata"):
        pipeline.reopen("execution-v3")


def test_reopen_accepts_effective_metadata_before_its_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    workbook = _build_completed_audit(tmp_path / "synthetic-audit.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text('{"cliente": "synthetic"}', encoding="utf-8")
    pipeline = _pipeline(tmp_path)
    original_checkpoint = pipeline._registry.record_checkpoint

    def fail_metadata_checkpoint(execution_id: str, stage: str, **kwargs):
        if stage == "metadata_interpretation":
            raise OSError("synthetic checkpoint failure")
        return original_checkpoint(execution_id, stage, **kwargs)

    monkeypatch.setattr(pipeline._registry, "record_checkpoint", fail_metadata_checkpoint)

    failed = _execute(pipeline, workbook, metadata_reference=metadata)
    reopened = pipeline.reopen("execution-v3")

    assert failed.execution.failure.category == "LIFECYCLE_REGISTRATION_FAILURE"
    assert failed.evidence.metadata_source is not None
    assert failed.evidence.effective_metadata == {"cliente": "synthetic"}
    assert reopened == failed
