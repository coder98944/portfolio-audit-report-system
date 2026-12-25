import ast
import hashlib
import inspect
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

import audit_system.reporting_publication as publication_module
from audit_system.completed_audit_report import extract_completed_audit
from audit_system.reporting_execution import ExecutionOutcome, ReportingExecutionRegistry
from audit_system.reporting_processing import ReportingProcessingPipeline
from audit_system.reporting_publication import (
    EXECUTIVE_RENDERER_ID,
    TECHNICAL_RENDERER_ID,
    ArtifactCurrentState,
    OutcomeRegistrationError,
    PublicationPreconditionError,
    RendererComponent,
    ReportingPublicationPipeline,
)
from tests.test_completed_audit_report import _build_completed_audit


def _storage(tmp_path: Path) -> Path:
    return tmp_path / "operational-storage"


def _v3_execution(
    tmp_path: Path,
    *,
    variant: str = "technical",
    metadata: dict[str, object] | None = None,
    execution_id: str = "execution-v4",
    processing_overrides: dict[str, object] | None = None,
):
    workbook = _build_completed_audit(tmp_path / f"PRIVATE-{execution_id}.xlsx")
    metadata_path = None
    if metadata is not None:
        metadata_path = tmp_path / f"metadata-{execution_id}.json"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    completed = ReportingProcessingPipeline(
        storage_root=_storage(tmp_path),
        execution_id_factory=lambda: execution_id,
        clock=lambda: datetime(2042, 1, 2, tzinfo=UTC),
        **(processing_overrides or {}),
    ).execute(
        workbook_reference=workbook,
        metadata_reference=metadata_path,
        requested_variant=variant,
        technical_origin="CLI",
    )
    return completed, workbook, metadata_path


def _publisher(tmp_path: Path, **overrides) -> ReportingPublicationPipeline:
    return ReportingPublicationPipeline(storage_root=_storage(tmp_path), **overrides)


def _execution_record(tmp_path: Path, execution_id: str = "execution-v4") -> Path:
    records = _storage(tmp_path) / "executions"
    return next(
        path
        for path in records.glob("*.json")
        if json.loads(path.read_text(encoding="utf-8"))["execution_id"] == execution_id
    )


def _publication_record(tmp_path: Path, execution_id: str = "execution-v4") -> Path:
    root = _storage(tmp_path) / "processing-evidence"
    return next(
        path
        for path in root.glob("id-*/publication.json")
        if json.loads(path.read_text(encoding="utf-8"))["execution_id"] == execution_id
    )


def _create_symlink(link: Path, target: Path, *, is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are not available on this platform: {error}")


def test_v4_rejects_execution_without_registered_result(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    record_path = _execution_record(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["checkpoints"] = record["checkpoints"][:2]
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(PublicationPreconditionError, match="registered structured result"):
        _publisher(tmp_path).publish("execution-v4")


@pytest.mark.parametrize("attempted_stage", [None, "synthetic_impossible_stage"])
def test_v4_rejects_complete_v3_history_with_impossible_attempted_stage(
    tmp_path: Path, attempted_stage: str | None
) -> None:
    _v3_execution(tmp_path)
    record_path = _execution_record(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["last_attempted_stage"] = (
        None
        if attempted_stage is None
        else {
            "stage": attempted_stage,
            "recorded_at": record["checkpoints"][-1]["recorded_at"],
        }
    )
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(PublicationPreconditionError, match="registered structured result"):
        _publisher(tmp_path).publish("execution-v4")

    with pytest.raises(PublicationPreconditionError, match="contradictory"):
        _publisher(tmp_path).reopen("execution-v4")


def test_v4_rejects_terminal_execution_without_rendering(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    registry = ReportingExecutionRegistry(archive_root=_storage(tmp_path))
    registry.record_failure(
        "execution-v4",
        stage="structured_result_registration",
        category="SYNTHETIC_TERMINAL_FAILURE",
        safe_message="La ejecución fue finalizada para esta prueba.",
        controlled_diagnostic="El estado terminal sintético impide publicar.",
    )
    calls = 0

    def renderer(_report, _metadata):
        nonlocal calls
        calls += 1
        return "<html></html>"

    pipeline = _publisher(
        tmp_path,
        renderers={"technical": RendererComponent("synthetic.renderer/1", renderer)},
    )

    with pytest.raises(PublicationPreconditionError, match="terminal"):
        pipeline.publish("execution-v4")

    assert calls == 0


def test_unsupported_renderer_is_a_controlled_failure(tmp_path: Path) -> None:
    _v3_execution(tmp_path, variant="technical")
    executive_only = RendererComponent(
        "synthetic.executive-only/1",
        lambda _report, _metadata: "<html></html>",
    )

    failed = _publisher(tmp_path, renderers={"executive": executive_only}).publish("execution-v4")

    assert failed.processing.execution.failure.category == "RENDERER_UNSUPPORTED"
    assert failed.artifact is None
    assert failed.processing.structured_result is not None


def test_injected_renderer_cannot_expand_the_contractual_variant_domain(
    tmp_path: Path,
) -> None:
    _v3_execution(tmp_path, variant="custom")
    registry = ReportingExecutionRegistry(archive_root=_storage(tmp_path))
    before = registry.get_execution("execution-v4")
    renderer_calls = 0

    def custom_renderer(_report, _metadata):
        nonlocal renderer_calls
        renderer_calls += 1
        return "<html></html>"

    pipeline = _publisher(
        tmp_path,
        renderers={"custom": RendererComponent("synthetic.custom-renderer/1", custom_renderer)},
    )

    with pytest.raises(PublicationPreconditionError, match="variant"):
        pipeline.publish("execution-v4")

    assert registry.get_execution("execution-v4") == before
    assert renderer_calls == 0
    assert not tuple((_storage(tmp_path) / "processing-evidence").glob("id-*/publication.json"))


@pytest.mark.parametrize(
    ("variant", "expected_identity", "layout_marker"),
    [
        ("technical", TECHNICAL_RENDERER_ID, '<details class="technical-details">'),
        ("executive", EXECUTIVE_RENDERER_ID, "size: Letter portrait"),
    ],
)
def test_default_renderer_publishes_registered_private_html(
    tmp_path: Path, variant: str, expected_identity: str, layout_marker: str
) -> None:
    completed, workbook, _ = _v3_execution(tmp_path, variant=variant)

    published = _publisher(tmp_path).publish("execution-v4")

    assert published.processing.structured_result == completed.structured_result
    assert published.processing.execution.outcome is ExecutionOutcome.SUCCESS
    assert [item.stage for item in published.processing.execution.checkpoints][-2:] == [
        "rendering",
        "artifact_publication",
    ]
    assert published.artifact.renderer_identity == expected_identity
    assert published.artifact.variant == variant
    assert published.artifact.artifact_type == "html"
    assert published.current_state is ArtifactCurrentState.AVAILABLE
    assert published.evidence.artifact.publication_registered is True
    identities = {
        item.name: item.value for item in published.processing.execution.supplied_identities
    }
    assert identities["renderer_implementation"] == expected_identity
    html_bytes = published.artifact_path.read_bytes()
    assert published.artifact.sha256 == hashlib.sha256(html_bytes).hexdigest()
    html = html_bytes.decode("utf-8")
    assert layout_marker in html
    assert workbook.name not in html
    assert str(workbook.resolve()) not in html


def test_executive_uses_frozen_effective_metadata_without_transforming_again(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(
        tmp_path,
        variant="executive",
        metadata={" Clíente ": "Historical <client>", "periodo": 2042},
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("metadata transformer must not run in V4")

    monkeypatch.setattr("audit_system.reporting_metadata.normalize_reporting_metadata", forbidden)
    published = _publisher(tmp_path).publish("execution-v4")
    html = published.artifact_path.read_text(encoding="utf-8")

    assert "Historical &lt;client&gt;" in html
    assert "2042" in html


def test_alternative_renderer_requires_identity_and_records_exact_identity(tmp_path: Path) -> None:
    _v3_execution(tmp_path)

    with pytest.raises(ValueError, match="identity"):
        RendererComponent("", lambda _report, _metadata: "<html></html>")

    component = RendererComponent(
        "synthetic.technical-renderer/7",
        lambda _report, _metadata: "<!doctype html><title>Synthetic</title>",
    )
    published = _publisher(tmp_path, renderers={"technical": component}).publish("execution-v4")
    identities = {
        item.name: item.value for item in published.processing.execution.supplied_identities
    }

    assert published.artifact.renderer_identity == "synthetic.technical-renderer/7"
    assert identities["renderer_implementation"] == "synthetic.technical-renderer/7"


def test_alternative_executive_renderer_is_valid_with_explicit_identity(tmp_path: Path) -> None:
    _v3_execution(tmp_path, variant="executive")
    component = RendererComponent(
        "synthetic.executive-renderer/3",
        lambda _report, _metadata: "<!doctype html><title>Executive synthetic</title>",
    )

    published = _publisher(tmp_path, renderers={"executive": component}).publish("execution-v4")

    assert published.artifact.renderer_identity == "synthetic.executive-renderer/3"
    assert published.artifact.variant == "executive"


def test_projection_only_claims_provenance_backed_by_the_processing_identity(
    tmp_path: Path,
) -> None:
    _v3_execution(
        tmp_path,
        processing_overrides={
            "extractor": extract_completed_audit,
            "processing_implementation_identity": "synthetic.processing/4",
        },
    )

    published = _publisher(tmp_path).publish("execution-v4")
    html = published.artifact_path.read_text(encoding="utf-8")

    assert "referenciado por SHA-256" in html
    assert "identificadores anónimos" not in html
    assert "agregado físico" not in html


def test_renderer_runs_after_identity_and_before_any_artifact_exists(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    observations: list[str] = []

    def renderer(report, metadata):
        execution = ReportingExecutionRegistry(archive_root=_storage(tmp_path)).get_execution(
            "execution-v4"
        )
        identities = {item.name: item.value for item in execution.supplied_identities}
        assert identities["renderer_implementation"] == "synthetic.renderer/2"
        assert execution.last_attempted_stage.stage == "rendering"
        assert not tuple(_storage(tmp_path).glob("reports/id-*/*.html"))
        assert report.source.filename == ""
        assert metadata == {}
        observations.append("candidate")
        return "<!doctype html><p>candidate</p>"

    published = _publisher(
        tmp_path,
        renderers={"technical": RendererComponent("synthetic.renderer/2", renderer)},
    ).publish("execution-v4")

    assert observations == ["candidate"]
    assert published.artifact is not None


def test_publication_projection_preserves_section_observations_and_sensor_details(
    tmp_path: Path,
) -> None:
    _v3_execution(tmp_path)
    projected_sections = []

    def renderer(report, _metadata):
        projected_sections.extend(report.current_audit.section_metrics)
        return "<!doctype html><p>synthetic projection</p>"

    _publisher(
        tmp_path,
        renderers={"technical": RendererComponent("synthetic.renderer/3", renderer)},
    ).publish("execution-v4")

    first_section = projected_sections[0]
    assert first_section.observation_notes == ("SENSITIVE OBSERVATION ALPHA",)
    assert first_section.sensor_mac == "SENSITIVE-SENSOR"
    assert first_section.zone_name == "SENSITIVE-ZONE-A"


def test_rendering_stage_attempt_failure_is_captured_without_running_renderer(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    original_stage_attempt = pipeline._registry.record_stage_attempt
    renderer_calls = 0

    def renderer(_report, _metadata):
        nonlocal renderer_calls
        renderer_calls += 1
        return "<html></html>"

    def fail_rendering_attempt(execution_id: str, stage: str, **kwargs):
        if stage == "rendering":
            raise OSError("synthetic lifecycle registration failure")
        return original_stage_attempt(execution_id, stage, **kwargs)

    pipeline = _publisher(
        tmp_path,
        renderers={"technical": RendererComponent("synthetic.renderer/8", renderer)},
    )
    monkeypatch.setattr(pipeline._registry, "record_stage_attempt", fail_rendering_attempt)

    failed = pipeline.publish("execution-v4")

    identities = {item.name: item.value for item in failed.processing.execution.supplied_identities}
    assert identities["renderer_implementation"] == "synthetic.renderer/8"
    assert failed.processing.execution.failure.category == "LIFECYCLE_REGISTRATION_FAILURE"
    assert failed.processing.execution.failure.stage == "rendering"
    assert (
        failed.processing.execution.last_attempted_stage.stage == "structured_result_registration"
    )
    assert renderer_calls == 0
    assert failed.evidence is None
    assert failed.artifact is None


def test_renderer_failure_preserves_v2_without_registering_artifact(tmp_path: Path) -> None:
    completed, _, _ = _v3_execution(tmp_path)

    def failure(_report, _metadata):
        raise RuntimeError("private renderer detail")

    failed = _publisher(
        tmp_path,
        renderers={"technical": RendererComponent("synthetic.renderer/3", failure)},
    ).publish("execution-v4")

    assert failed.processing.execution.failure.category == "RENDERER_FAILURE"
    assert failed.processing.structured_result == completed.structured_result
    assert failed.artifact is None
    assert "private renderer detail" not in failed.processing.execution.failure.safe_message


def test_initial_and_candidate_evidence_failures_remain_reopenable(
    tmp_path: Path, monkeypatch
) -> None:
    for boundary in ("initial", "candidate"):
        case = tmp_path / boundary
        case.mkdir()
        _v3_execution(case)
        pipeline = _publisher(case)
        if boundary == "initial":
            monkeypatch.setattr(
                pipeline,
                "_write_new_evidence",
                lambda _evidence: (_ for _ in ()).throw(OSError("synthetic initial failure")),
            )
        else:
            monkeypatch.setattr(
                pipeline,
                "_write_evidence",
                lambda _evidence: (_ for _ in ()).throw(OSError("synthetic candidate failure")),
            )

        failed = pipeline.publish("execution-v4")
        reopened = _publisher(case).reopen("execution-v4")

        assert reopened == failed
        assert failed.artifact is None
        assert failed.processing.execution.failure.category == (
            "PUBLICATION_EVIDENCE_INITIALIZATION_FAILURE"
            if boundary == "initial"
            else "PUBLICATION_EVIDENCE_REGISTRATION_FAILURE"
        )


def test_staging_and_hash_failures_do_not_register_artifact(tmp_path: Path) -> None:
    for failure_kind in ("stage", "hash"):
        case = tmp_path / failure_kind
        case.mkdir()
        _v3_execution(case)

        def failing_stager(_candidate, _directory):
            raise OSError("private staging detail")

        def failing_hasher(_path):
            raise OSError("private hash detail")

        overrides = (
            {"candidate_stager": failing_stager}
            if failure_kind == "stage"
            else {"artifact_hasher": failing_hasher}
        )
        failed = _publisher(case, **overrides).publish("execution-v4")

        assert failed.artifact is None
        assert failed.processing.execution.failure.category == (
            "ARTIFACT_STAGING_FAILURE" if failure_kind == "stage" else "ARTIFACT_HASHING_FAILURE"
        )


def test_publication_collision_never_overwrites_or_registers(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    destination = pipeline._artifact_namespace("execution-v4") / "technical.html"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"existing synthetic bytes")

    failed = pipeline.publish("execution-v4")

    assert failed.processing.execution.failure.category == "ARTIFACT_PUBLICATION_COLLISION"
    assert failed.artifact is None
    assert destination.read_bytes() == b"existing synthetic bytes"


def test_published_file_with_registry_failure_remains_unrecognized(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    original_write = pipeline._write_evidence

    def fail_artifact_registration(evidence):
        if evidence.artifact is not None:
            raise OSError("synthetic registry failure")
        original_write(evidence)

    monkeypatch.setattr(pipeline, "_write_evidence", fail_artifact_registration)

    failed = pipeline.publish("execution-v4")
    reopened = _publisher(tmp_path).reopen("execution-v4")

    assert failed.processing.execution.failure.category == "ARTIFACT_REGISTRATION_FAILURE"
    assert failed.artifact is None
    assert reopened.artifact is None
    assert tuple(_storage(tmp_path).glob("reports/id-*/*.html"))


def test_visible_artifact_registry_after_sync_failure_is_recognized_as_partial(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)

    def publish_then_fail_future_directory_sync(staged: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.link(staged, destination)

        def fail_sync(_directory: Path) -> None:
            raise OSError("synthetic directory sync failure")

        monkeypatch.setattr(publication_module, "_sync_directory", fail_sync)

    failed = _publisher(
        tmp_path,
        artifact_publisher=publish_then_fail_future_directory_sync,
    ).publish("execution-v4")
    reopened = _publisher(tmp_path).reopen("execution-v4")

    assert (
        failed.processing.execution.failure.category == "ARTIFACT_REGISTRATION_DURABILITY_FAILURE"
    )
    assert failed.artifact is not None
    assert reopened.artifact == failed.artifact
    assert reopened.current_state is ArtifactCurrentState.AVAILABLE
    assert failed.processing.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert "artifact_publication" not in {
        item.stage for item in failed.processing.execution.checkpoints
    }


def test_registered_artifact_with_checkpoint_failure_is_partial_without_success(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    original_checkpoint = pipeline._registry.record_checkpoint

    def fail_publication_checkpoint(execution_id: str, stage: str, **kwargs):
        if stage == "artifact_publication":
            raise OSError("synthetic checkpoint failure")
        return original_checkpoint(execution_id, stage, **kwargs)

    monkeypatch.setattr(pipeline._registry, "record_checkpoint", fail_publication_checkpoint)
    failed = pipeline.publish("execution-v4")

    assert failed.artifact is not None
    assert failed.processing.execution.failure.category == "LIFECYCLE_REGISTRATION_FAILURE"
    assert failed.processing.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert "artifact_publication" not in {
        item.stage for item in failed.processing.execution.checkpoints
    }


def test_rendering_checkpoint_failure_keeps_candidate_evidence_only(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    original_checkpoint = pipeline._registry.record_checkpoint

    def fail_rendering_checkpoint(execution_id: str, stage: str, **kwargs):
        if stage == "rendering":
            raise OSError("synthetic checkpoint failure")
        return original_checkpoint(execution_id, stage, **kwargs)

    monkeypatch.setattr(pipeline._registry, "record_checkpoint", fail_rendering_checkpoint)
    failed = pipeline.publish("execution-v4")

    assert failed.evidence.candidate_sha256 is not None
    assert failed.artifact is None
    assert failed.processing.execution.failure.category == "LIFECYCLE_REGISTRATION_FAILURE"


def test_publication_failure_does_not_register_artifact(tmp_path: Path) -> None:
    _v3_execution(tmp_path)

    def fail_publication(_staged: Path, _destination: Path) -> None:
        raise OSError("private publication detail")

    failed = _publisher(tmp_path, artifact_publisher=fail_publication).publish("execution-v4")

    assert failed.processing.execution.failure.category == "ARTIFACT_PUBLICATION_FAILURE"
    assert failed.artifact is None


def test_record_success_failure_keeps_registered_artifact_and_absent_outcome(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)

    def fail_success(_execution_id, **_kwargs):
        raise OSError("synthetic success registration failure")

    monkeypatch.setattr(pipeline._registry, "record_success", fail_success)

    with pytest.raises(OutcomeRegistrationError):
        pipeline.publish("execution-v4")

    reopened = _publisher(tmp_path).reopen("execution-v4")
    assert reopened.artifact is not None
    assert reopened.processing.execution.outcome is None
    assert "artifact_publication" in {
        item.stage for item in reopened.processing.execution.checkpoints
    }


def test_success_revalidates_registered_artifact_namespace_after_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    original_checkpoint = pipeline._registry.record_checkpoint
    outside = tmp_path / "outside-before-success"

    def redirect_after_publication_checkpoint(execution_id: str, stage: str, **kwargs):
        checkpoint = original_checkpoint(execution_id, stage, **kwargs)
        if stage == "artifact_publication":
            namespace = pipeline._artifact_namespace(execution_id)
            shutil.move(namespace, outside)
            _create_symlink(namespace, outside, is_directory=True)
        return checkpoint

    monkeypatch.setattr(
        pipeline._registry,
        "record_checkpoint",
        redirect_after_publication_checkpoint,
    )

    with pytest.raises(OutcomeRegistrationError, match="verified"):
        pipeline.publish("execution-v4")

    execution = ReportingExecutionRegistry(archive_root=_storage(tmp_path)).get_execution(
        "execution-v4"
    )
    assert execution.outcome is None
    assert "artifact_publication" in {item.stage for item in execution.checkpoints}


def test_reopen_never_renders_and_reports_current_integrity(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    published = _publisher(tmp_path).publish("execution-v4")

    def forbidden(_report, _metadata):
        raise AssertionError("renderer must not run during reopen")

    reader = _publisher(
        tmp_path,
        renderers={"technical": RendererComponent(TECHNICAL_RENDERER_ID, forbidden)},
    )
    assert reader.reopen("execution-v4").current_state is ArtifactCurrentState.AVAILABLE
    published.artifact_path.write_bytes(b"tampered")
    tampered = reader.reopen("execution-v4")
    assert tampered.current_state is ArtifactCurrentState.NOT_INTEGRAL
    assert tampered.processing.execution.outcome is ExecutionOutcome.SUCCESS
    published.artifact_path.unlink()
    missing = reader.reopen("execution-v4")
    assert missing.current_state is ArtifactCurrentState.UNAVAILABLE
    assert missing.processing.execution.outcome is ExecutionOutcome.SUCCESS


def test_orphan_file_is_not_adopted(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    orphan = pipeline._artifact_namespace("execution-v4") / "technical.html"
    orphan.parent.mkdir(parents=True)
    orphan.write_text("orphan", encoding="utf-8")

    reopened = pipeline.reopen("execution-v4")

    assert reopened.artifact is None
    assert reopened.artifact_path is None


def test_reopen_rejects_cross_execution_and_symlink_artifact_references(tmp_path: Path) -> None:
    _v3_execution(tmp_path, execution_id="execution-a")
    _publisher(tmp_path).publish("execution-a")
    _v3_execution(tmp_path, execution_id="execution-b")
    published_b = _publisher(tmp_path).publish("execution-b")
    record_path = _publication_record(tmp_path, "execution-a")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record_b = json.loads(_publication_record(tmp_path, "execution-b").read_text(encoding="utf-8"))
    record["artifact"]["reference"] = record_b["artifact"]["reference"]
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(PublicationPreconditionError, match="namespace"):
        _publisher(tmp_path).reopen("execution-a")

    outside = tmp_path / "outside.html"
    shutil.copyfile(published_b.artifact_path, outside)
    published_b.artifact_path.unlink()
    _create_symlink(published_b.artifact_path, outside)
    with pytest.raises(PublicationPreconditionError, match="namespace"):
        _publisher(tmp_path).reopen("execution-b")


def test_publish_rejects_preexisting_artifact_namespace_symlink_escape(
    tmp_path: Path,
) -> None:
    _v3_execution(tmp_path)
    pipeline = _publisher(tmp_path)
    execution_name = pipeline._processing_namespace("execution-v4").name
    outside = tmp_path / "outside-reports"
    outside.mkdir()
    namespace = _storage(tmp_path) / "reports" / execution_name
    namespace.parent.mkdir()
    _create_symlink(namespace, outside, is_directory=True)

    failed = pipeline.publish("execution-v4")

    assert failed.processing.execution.failure.category == "ARTIFACT_PUBLICATION_FAILURE"
    assert not tuple(outside.iterdir())
    assert failed.artifact is None


def test_post_publication_revalidation_rejects_namespace_replaced_by_symlink(
    tmp_path: Path,
) -> None:
    _v3_execution(tmp_path)
    outside = tmp_path / "outside-after-validation"
    outside.mkdir()

    def redirect_after_validation(staged: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True)
        destination.parent.rmdir()
        _create_symlink(destination.parent, outside, is_directory=True)
        os.link(staged, destination)

    failed = _publisher(tmp_path, artifact_publisher=redirect_after_validation).publish(
        "execution-v4"
    )

    assert failed.processing.execution.failure.category == "ARTIFACT_PUBLICATION_FAILURE"
    assert failed.artifact is None
    assert failed.processing.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE
    assert "artifact_publication" not in {
        item.stage for item in failed.processing.execution.checkpoints
    }
    assert tuple(outside.glob("*.html"))


def test_reopen_rejects_artifact_namespace_redirected_to_another_execution(
    tmp_path: Path,
) -> None:
    _v3_execution(tmp_path, execution_id="execution-a")
    published_a = _publisher(tmp_path).publish("execution-a")
    _v3_execution(tmp_path, execution_id="execution-b")
    published_b = _publisher(tmp_path).publish("execution-b")
    namespace_a = published_a.artifact_path.parent
    namespace_b = published_b.artifact_path.parent
    shutil.rmtree(namespace_a)
    _create_symlink(namespace_a, namespace_b, is_directory=True)

    with pytest.raises(PublicationPreconditionError, match="namespace"):
        _publisher(tmp_path).reopen("execution-a")


@pytest.mark.parametrize("unsafe_reference", ["../outside.html", "C:/outside.html"])
def test_reopen_rejects_traversal_and_absolute_artifact_references(
    tmp_path: Path, unsafe_reference: str
) -> None:
    _v3_execution(tmp_path)
    _publisher(tmp_path).publish("execution-v4")
    record_path = _publication_record(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["artifact"]["reference"] = unsafe_reference
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(PublicationPreconditionError, match="namespace"):
        _publisher(tmp_path).reopen("execution-v4")


def test_reopen_rejects_renderer_identity_and_checkpoint_contradictions(
    tmp_path: Path,
) -> None:
    for mutation in ("identity", "checkpoint"):
        case = tmp_path / mutation
        case.mkdir()
        _v3_execution(case)
        _publisher(case).publish("execution-v4")
        execution_path = _execution_record(case)
        execution = json.loads(execution_path.read_text(encoding="utf-8"))
        if mutation == "identity":
            renderer_identity = next(
                item
                for item in execution["supplied_identities"]
                if item["name"] == "renderer_implementation"
            )
            renderer_identity["value"] = "synthetic.changed-renderer/9"
        else:
            execution["checkpoints"] = execution["checkpoints"][:-1]
        execution_path.write_text(json.dumps(execution), encoding="utf-8")

        with pytest.raises(PublicationPreconditionError):
            _publisher(case).reopen("execution-v4")


@pytest.mark.parametrize(
    "mutation",
    (
        "missing_field",
        "unknown_field",
        "wrong_type",
        "execution_id",
        "variant",
        "renderer_identity",
        "candidate_sha",
        "artifact_sha",
        "publication_registered",
        "reference",
        "contract_identity",
    ),
)
def test_reopen_rejects_corrupt_publication_document(tmp_path: Path, mutation: str) -> None:
    _v3_execution(tmp_path)
    _publisher(tmp_path).publish("execution-v4")
    record_path = _publication_record(tmp_path)
    record = json.loads(record_path.read_text(encoding="utf-8"))

    if mutation == "missing_field":
        record.pop("candidate_sha256")
    elif mutation == "unknown_field":
        record["unexpected"] = "synthetic"
    elif mutation == "wrong_type":
        record["artifact"] = []
    elif mutation == "execution_id":
        record["execution_id"] = "different-execution"
    elif mutation == "variant":
        record["variant"] = "executive"
    elif mutation == "renderer_identity":
        record["renderer_identity"] = "synthetic.changed-renderer/2"
    elif mutation == "candidate_sha":
        record["candidate_sha256"] = "not-a-sha"
    elif mutation == "artifact_sha":
        record["artifact"]["sha256"] = "not-a-sha"
    elif mutation == "publication_registered":
        record["artifact"]["publication_registered"] = False
    elif mutation == "reference":
        record["artifact"]["reference"] = "../outside.html"
    else:
        record["contract_identity"] = "synthetic.publication/99"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(PublicationPreconditionError):
        _publisher(tmp_path).reopen("execution-v4")


def test_reopen_rejects_publication_sidecar_symlink_escape(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    _publisher(tmp_path).publish("execution-v4")
    publication_path = _publication_record(tmp_path)
    outside = tmp_path / "outside-publication.json"
    shutil.move(publication_path, outside)
    _create_symlink(publication_path, outside)

    with pytest.raises(PublicationPreconditionError, match="evidence escapes"):
        _publisher(tmp_path).reopen("execution-v4")


def test_general_listing_and_module_dependencies_remain_private(tmp_path: Path) -> None:
    _v3_execution(tmp_path)
    published = _publisher(tmp_path).publish("execution-v4")
    listing = _publisher(tmp_path).list_executions()
    serialized = repr(listing)

    assert published.artifact.reference not in serialized
    assert str(published.artifact_path) not in serialized
    tree = ast.parse(inspect.getsource(publication_module))
    calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "extract_completed_audit" not in calls
    assert "normalize_reporting_metadata" not in calls
    source = inspect.getsource(publication_module)
    assert "extract_completed_audit" not in source
    assert "normalize_reporting_metadata" not in source
