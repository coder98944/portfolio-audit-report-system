import asyncio
import time
from base64 import urlsafe_b64encode
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from threading import Event
from threading import Thread as RealThread
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import audit_system.operator_web as operator_web_module
import audit_system.reporting_processing as processing_module
from audit_system.operator_generation import OperatorGenerationRequest
from audit_system.operator_web import (
    ActiveGenerationCoordinator,
    ExecutionIdWebToken,
    GenerationAlreadyActiveError,
    InvalidExecutionIdWebToken,
    OperatorWebSettings,
    create_operator_app,
)
from audit_system.reporting_execution import (
    ExecutionOutcome,
    OperatorRequestFacts,
    ReportingExecutionRegistry,
)
from audit_system.reporting_operations import (
    AvailableArtifactContent,
    OperationalExecutionDetail,
    OperationalFailure,
    OperationalRetryEligibility,
    ReportingOperations,
)
from audit_system.reporting_processing import ReportingProcessingPipeline
from audit_system.reporting_publication import (
    TECHNICAL_RENDERER_ID,
    ArtifactCurrentState,
    RendererComponent,
    ReportingPublicationPipeline,
)
from tests.test_completed_audit_report import _build_completed_audit


class _AccessibilityParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.described_by: list[str] = []

    def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if attributes.get("id"):
            self.ids.append(attributes["id"] or "")
        if attributes.get("aria-describedby"):
            self.described_by.extend((attributes["aria-describedby"] or "").split())


def _generation_client(tmp_path: Path) -> tuple[TestClient, ReportingOperations, Path]:
    storage = tmp_path / "storage"
    staging = tmp_path / "staging"
    operations = ReportingOperations(storage_root=storage)
    app = create_operator_app(
        operations=operations,
        web_settings=OperatorWebSettings(max_upload_bytes=5_000_000, staging_root=staging),
    )
    return TestClient(app, base_url="http://127.0.0.1"), operations, staging


def _valid_operator_form(**overrides: str) -> dict[str, str]:
    values = {
        "store": "Tienda Centro",
        "assignment_date": "2026-08-29",
        "assignment_date_confirmed": "yes",
        "responsible_auditor": "Analista QA",
        "prepared_by": "Operador Reporte",
        "requested_variant": "executive",
        "reporting_readiness_declared": "yes",
    }
    values.update(overrides)
    return values


def _wait_for_detail(client: TestClient, generation_url: str) -> str:
    for _ in range(100):
        response = client.get(generation_url, follow_redirects=False)
        if response.status_code == 303:
            return response.headers["location"]
        assert response.status_code == 200
        time.sleep(0.02)
    raise AssertionError("generation did not complete")


def _execution_url(execution_id: str) -> str:
    token = ExecutionIdWebToken.from_execution_id(execution_id)
    return f"/executions/{token.value}"


def _artifact_url(execution_id: str, *, download: bool = False) -> str:
    suffix = "/artifact/download" if download else "/artifact"
    return f"{_execution_url(execution_id)}{suffix}"


def _execution_id_from_detail_url(detail_url: str) -> str:
    token = detail_url.rstrip("/").rsplit("/", 1)[-1]
    return ExecutionIdWebToken(token).to_execution_id()


def _retryable_detail(execution_id: str) -> OperationalExecutionDetail:
    return OperationalExecutionDetail(
        execution_id=execution_id,
        created_at=datetime(2042, 1, 1, tzinfo=UTC),
        requested_variant="technical",
        outcome=ExecutionOutcome.CAPTURED_FAILURE,
        failure=OperationalFailure(
            stage="rendering",
            category="RENDERER_FAILURE",
            safe_message="No fue posible producir el reporte.",
        ),
        last_attempted_stage="rendering",
        checkpoints=(),
        retry_of_execution_id=None,
        artifact_state=None,
        result=None,
        retry_eligibility=OperationalRetryEligibility(retryable=True, safe_reason=None),
    )


@pytest.mark.parametrize(
    "execution_id",
    (
        "../outside-storage",
        "a/b",
        "..",
        "a b",
        "%2F",
        "ejecución-ñ",
        "?",
        "#",
        "&",
    ),
)
def test_execution_id_web_token_is_url_safe_and_reversible(execution_id: str) -> None:
    token = ExecutionIdWebToken.from_execution_id(execution_id)

    assert token.value
    assert all(character.isalnum() or character in "-_" for character in token.value)
    assert token.to_execution_id() == execution_id


@pytest.mark.parametrize("token", ("", ".", "%%%", "YQ==", "_w"))
def test_malformed_execution_id_web_token_is_rejected(token: str) -> None:
    with pytest.raises(InvalidExecutionIdWebToken):
        ExecutionIdWebToken(token).to_execution_id()


def test_all_execution_http_routes_use_one_token_and_restore_opaque_ids(tmp_path: Path) -> None:
    execution_ids = (
        "../outside-storage",
        "a/b",
        "..",
        "a b",
        "%2F",
        "ejecución-ñ",
        "?",
        "#",
        "&",
    )
    storage = tmp_path / "storage"
    identifiers = iter(execution_ids)
    registry = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: next(identifiers),
    )
    for _ in execution_ids:
        registry.create_execution(technical_origin="CLI", requested_variant="technical")
    durable_operations = ReportingOperations(storage_root=storage)

    class RecordingOperations:
        def __init__(self) -> None:
            self.detail_ids: list[str] = []
            self.artifact_ids: list[str] = []

        def query_execution_history(self, query):
            return durable_operations.query_execution_history(query)

        def get_execution_detail(self, execution_id: str) -> OperationalExecutionDetail:
            self.detail_ids.append(execution_id)
            return OperationalExecutionDetail(
                execution_id=execution_id,
                created_at=datetime(2042, 1, 1, tzinfo=UTC),
                requested_variant="technical",
                outcome=None,
                failure=None,
                last_attempted_stage=None,
                checkpoints=(),
                retry_of_execution_id=None,
                artifact_state=ArtifactCurrentState.AVAILABLE,
                result=None,
                retry_eligibility=OperationalRetryEligibility(
                    retryable=False,
                    safe_reason="Esta ejecución no es apta para reprocesamiento.",
                ),
            )

        def read_available_artifact(self, execution_id: str) -> AvailableArtifactContent:
            self.artifact_ids.append(execution_id)
            return AvailableArtifactContent(
                content=b"<html>synthetic</html>",
                media_type="text/html; charset=utf-8",
                download_name="audit-report.html",
            )

    operations = RecordingOperations()
    client = TestClient(create_operator_app(operations=operations))

    history = client.get("/history")

    assert history.status_code == 200
    for execution_id in execution_ids:
        token = ExecutionIdWebToken.from_execution_id(execution_id).value
        assert f"/executions/{token}" in history.text
        detail = client.get(f"/executions/{token}")
        opened = client.get(f"/executions/{token}/artifact")
        downloaded = client.get(f"/executions/{token}/artifact/download")
        assert detail.status_code == opened.status_code == downloaded.status_code == 200
        assert opened.content == downloaded.content == b"<html>synthetic</html>"

    assert operations.detail_ids == list(execution_ids)
    assert operations.artifact_ids == [
        execution_id for execution_id in execution_ids for _ in range(2)
    ]


@pytest.mark.parametrize(
    "path",
    (
        "/executions/invalid.token",
        "/executions/invalid.token/artifact",
        "/executions/invalid.token/artifact/download",
        "/executions/invalid.token/retry",
    ),
)
def test_invalid_execution_token_is_safe_and_never_reaches_operations(path: str) -> None:
    class ForbiddenOperations:
        def get_execution_detail(self, _execution_id: str):
            raise AssertionError("invalid token must not reach detail")

        def read_available_artifact(self, _execution_id: str):
            raise AssertionError("invalid token must not reach artifact access")

    client = TestClient(create_operator_app(operations=ForbiddenOperations()))

    response = client.get(path)

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert "Ejecución no encontrada" in response.text
    assert "Traceback" not in response.text


def test_invalid_retry_token_post_is_safe_and_never_reaches_operations() -> None:
    class ForbiddenOperations:
        def get_execution_detail(self, _execution_id: str):
            raise AssertionError("invalid retry token must not reach operations")

        def retry(self, _execution_id: str, *, technical_origin, on_execution_created):
            raise AssertionError("invalid retry token must not reach operations")

    client = TestClient(
        create_operator_app(operations=ForbiddenOperations()),
        base_url="http://127.0.0.1",
    )

    response = client.post(
        "/executions/invalid.token/retry",
        data={"retry_confirmed": "yes"},
        headers={"Origin": "http://127.0.0.1"},
    )

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert "Ejecución no encontrada" in response.text
    assert "Traceback" not in response.text


def test_new_audit_form_defaults_to_executive_and_requires_explicit_readiness(
    tmp_path: Path,
) -> None:
    client, _, _ = _generation_client(tmp_path)

    response = client.get("/audits/new")

    assert response.status_code == 200
    assert 'value="executive" checked' in response.text
    assert "People counting demo" in response.text
    assert 'name="reporting_readiness_declared"' in response.text
    assert 'name="workbook"' in response.text
    assert f'value="{date.today().isoformat()}"' in response.text
    assert 'name="assignment_date_confirmed"' in response.text


@pytest.mark.parametrize("variant", ["executive", "technical"])
def test_valid_operator_form_runs_end_to_end_and_redirects_to_existing_detail(
    tmp_path: Path, variant: str
) -> None:
    client, operations, staging = _generation_client(tmp_path)
    workbook = _build_completed_audit(tmp_path / "PRIVATE-original-name.xlsx")

    started = client.post(
        "/audits",
        data=_valid_operator_form(requested_variant=variant),
        files={
            "workbook": (
                "PRIVATE-original-name.xlsx",
                workbook.read_bytes(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    assert started.status_code == 303
    assert started.headers["location"].startswith("/generations/")
    detail_url = _wait_for_detail(client, started.headers["location"])
    detail = client.get(detail_url)
    execution_id = _execution_id_from_detail_url(detail_url)
    assert detail_url == _execution_url(execution_id)
    projected = operations.get_execution_detail(execution_id)
    processing = (
        ReportingPublicationPipeline(storage_root=tmp_path / "storage")
        .reopen(execution_id)
        .processing
    )
    assert detail.status_code == 200
    assert "Reporte disponible" in detail.text
    assert "Filas/eventos revisados" in detail.text
    assert "Siguientes pasos manuales" in detail.text
    assert projected.request_context is not None
    assert projected.requested_variant == variant
    assert projected.request_context.store == "Tienda Centro"
    assert projected.request_context.reviewed_by is None
    artifact = operations.read_available_artifact(execution_id).content.decode("utf-8")
    assert "Tienda Centro" in artifact
    assert "People counting demo" in artifact
    assert "Fecha de asignación" in artifact
    assert "Analista QA" in artifact
    assert "Operador Reporte" in artifact
    assert "PRIVATE-original-name.xlsx" not in detail.text
    assert "PRIVATE-original-name.xlsx" not in artifact
    assert processing.workbook_path is not None
    assert processing.workbook_path.name == "workbook.xlsx"
    assert not tuple(staging.glob("operator-upload-*"))


@pytest.mark.parametrize(
    ("removed_field", "override"),
    [
        ("store", None),
        ("assignment_date", None),
        ("assignment_date_confirmed", None),
        ("responsible_auditor", None),
        ("prepared_by", None),
        ("reporting_readiness_declared", None),
    ],
)
def test_incomplete_operator_form_creates_no_execution(
    tmp_path: Path, removed_field: str, override: str | None
) -> None:
    client, operations, _ = _generation_client(tmp_path)
    form = _valid_operator_form()
    if override is None:
        form.pop(removed_field)
    else:
        form[removed_field] = override

    response = client.post(
        "/audits",
        data=form,
        files={"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
    )

    assert response.status_code == 422
    assert operations.list_executions() == ()


@pytest.mark.parametrize(
    ("confirmation", "submitted_value"),
    [
        (confirmation, submitted_value)
        for confirmation in ("assignment_date_confirmed", "reporting_readiness_declared")
        for submitted_value in (None, "", "false", "0", "no", "arbitrary")
    ],
)
def test_operator_confirmations_accept_only_the_explicit_yes_value(
    tmp_path: Path,
    confirmation: str,
    submitted_value: str | None,
) -> None:
    client, operations, staging = _generation_client(tmp_path)
    form = _valid_operator_form()
    if submitted_value is None:
        form.pop(confirmation)
    else:
        form[confirmation] = submitted_value

    response = client.post(
        "/audits",
        data=form,
        files={"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert operations.list_executions() == ()
    assert not tuple(staging.glob("operator-upload-*"))


@pytest.mark.parametrize("declared_length", [None, "1"])
def test_request_stream_beyond_bounded_transport_limit_is_rejected_before_parsing(
    tmp_path: Path,
    declared_length: str | None,
) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    staging = tmp_path / "staging"
    app = create_operator_app(
        operations=operations,
        web_settings=OperatorWebSettings(
            max_upload_bytes=8,
            staging_root=staging,
        ),
    )
    headers = [
        (b"host", b"127.0.0.1"),
        (b"content-type", b"multipart/form-data; boundary=synthetic"),
        (b"origin", b"http://127.0.0.1"),
    ]
    if declared_length is not None:
        headers.append((b"content-length", declared_length.encode("ascii")))
    multipart_prefix = (
        b"--synthetic\r\n"
        b'Content-Disposition: form-data; name="workbook"; filename="audit.xlsx"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
    )
    multipart_suffix = b"\r\n--synthetic--\r\n"
    chunks = [multipart_prefix, b"x" * 32_768, b"y" * 32_768, b"z", multipart_suffix]
    consumed_chunks = 0
    response_messages = []

    async def exchange() -> None:
        async def receive():
            nonlocal consumed_chunks
            chunk = chunks[consumed_chunks]
            consumed_chunks += 1
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": consumed_chunks < len(chunks),
            }

        async def send(message):
            response_messages.append(message)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/audits",
                "raw_path": b"/audits",
                "query_string": b"",
                "root_path": "",
                "headers": headers,
                "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 80),
            },
            receive,
            send,
        )

    asyncio.run(exchange())

    response_start = next(
        message for message in response_messages if message["type"] == "http.response.start"
    )
    response_headers = dict(response_start["headers"])
    assert response_start["status"] == 413
    assert response_headers[b"cache-control"] == b"no-store"
    assert operations.list_executions() == ()
    assert not tuple(staging.glob("operator-upload-*"))
    assert consumed_chunks < len(chunks)


def test_workbook_exactly_at_configured_upload_limit_is_accepted(tmp_path: Path) -> None:
    workbook_bytes = b"not-an-xlsx"
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    staging = tmp_path / "staging"
    client = TestClient(
        create_operator_app(
            operations=operations,
            web_settings=OperatorWebSettings(
                max_upload_bytes=len(workbook_bytes),
                staging_root=staging,
            ),
        ),
        base_url="http://127.0.0.1",
    )

    started = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", workbook_bytes, "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    assert started.status_code == 303
    _wait_for_detail(client, started.headers["location"])
    assert len(operations.list_executions()) == 1
    assert not tuple(staging.glob("operator-upload-*"))


@pytest.mark.parametrize(
    "files",
    [
        [("workbook", ("audit.csv", b"data", "text/csv"))],
        [
            ("workbook", ("one.xlsx", b"one", "application/octet-stream")),
            ("workbook", ("two.xlsx", b"two", "application/octet-stream")),
        ],
        [("workbook", ("empty.xlsx", b"", "application/octet-stream"))],
    ],
)
def test_invalid_or_incomplete_upload_creates_no_execution(tmp_path: Path, files) -> None:
    client, operations, staging = _generation_client(tmp_path)

    response = client.post(
        "/audits",
        data=_valid_operator_form(),
        files=files,
        headers={"Origin": "http://127.0.0.1"},
    )

    assert response.status_code == 422
    assert operations.list_executions() == ()
    assert not tuple(staging.glob("operator-upload-*"))


def test_upload_limit_and_cross_origin_request_are_rejected_before_execution(
    tmp_path: Path,
) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    staging = tmp_path / "staging"
    app = create_operator_app(
        operations=operations,
        web_settings=OperatorWebSettings(
            max_upload_bytes=4,
            staging_root=staging,
        ),
    )
    client = TestClient(app, base_url="http://127.0.0.1")
    oversized = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"12345", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
    )
    cross_origin = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"1234", "application/octet-stream")},
        headers={"Origin": "https://malicious.invalid"},
    )
    hostile_host = TestClient(app, base_url="http://malicious.invalid").post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"1234", "application/octet-stream")},
        headers={"Origin": "http://malicious.invalid"},
    )

    assert oversized.status_code == 413
    assert cross_origin.status_code == 403
    assert hostile_host.status_code == 403
    assert oversized.headers["cache-control"] == "no-store"
    assert cross_origin.headers["cache-control"] == "no-store"
    assert operations.list_executions() == ()
    assert not tuple(staging.glob("operator-upload-*"))


def test_invalid_xlsx_content_becomes_a_durable_captured_failure(tmp_path: Path) -> None:
    client, operations, _ = _generation_client(tmp_path)

    started = client.post(
        "/audits",
        data=_valid_operator_form(requested_variant="technical"),
        files={"workbook": ("audit.xlsx", b"not an xlsx", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    detail_url = _wait_for_detail(client, started.headers["location"])
    detail = operations.get_execution_detail(_execution_id_from_detail_url(detail_url))
    page = client.get(detail_url)
    assert detail.outcome is not None
    assert detail.outcome.value == "captured_failure"
    assert detail.requested_variant == "technical"
    assert page.status_code == 200
    assert "Corregir archivo y generar nuevamente" in page.text
    assert "Traceback" not in page.text
    assert str(tmp_path) not in page.text
    assert len(operations.list_executions()) == 1


def test_declared_operator_context_is_escaped_and_does_not_expose_staging_paths(
    tmp_path: Path,
) -> None:
    client, _, staging = _generation_client(tmp_path)
    workbook = _build_completed_audit(tmp_path / "PRIVATE.xlsx")
    started = client.post(
        "/audits",
        data=_valid_operator_form(store="<script>alert('x')</script>"),
        files={"workbook": ("PRIVATE.xlsx", workbook.read_bytes(), "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    detail = client.get(_wait_for_detail(client, started.headers["location"]))

    assert "<script>alert" not in detail.text
    assert "&lt;script&gt;" in detail.text
    assert str(staging) not in detail.text
    assert "PRIVATE.xlsx" not in detail.text


def test_generation_coordinator_atomically_allows_only_one_core_invocation(
    tmp_path: Path,
) -> None:
    entered = Event()
    release = Event()

    class BlockingOperations:
        calls = 0

        def generate_operator(self, _request, *, on_execution_created):
            self.calls += 1
            on_execution_created("core-created-id")
            entered.set()
            release.wait(timeout=5)
            raise RuntimeError("synthetic unexpected failure")

    operations = BlockingOperations()
    coordinator = ActiveGenerationCoordinator(operations)
    request = OperatorGenerationRequest(
        workbook_reference=tmp_path / "audit.xlsx",
        store="Tienda",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="QA",
        prepared_by="QA",
        reporting_readiness_declared=True,
        requested_variant="executive",
    )
    first = coordinator.start(request, cleanup=lambda: None)
    assert entered.wait(timeout=5)

    with pytest.raises(GenerationAlreadyActiveError):
        coordinator.start(request, cleanup=lambda: None)

    snapshot = coordinator.get(first)
    assert snapshot is not None
    assert snapshot.execution_id == "core-created-id"
    assert operations.calls == 1
    assert ActiveGenerationCoordinator(operations).active() is None
    release.set()
    for _ in range(100):
        if coordinator.active() is None:
            break
        time.sleep(0.01)
    assert coordinator.active() is None


def test_retry_uses_the_same_active_generation_coordinator(tmp_path: Path) -> None:
    entered = Event()
    release = Event()

    class Operations:
        retry_calls: list[str] = []
        generation_calls = 0

        def retry(self, execution_id: str, *, technical_origin, on_execution_created):
            assert technical_origin == "OPERATOR_EXPERIENCE"
            self.retry_calls.append(execution_id)
            on_execution_created("child-from-core")
            entered.set()
            release.wait(timeout=5)
            return SimpleNamespace(execution=SimpleNamespace(execution_id="child-from-core"))

        def generate_operator(self, _request, *, on_execution_created):
            self.generation_calls += 1
            raise AssertionError("normal generation must remain excluded")

    operations = Operations()
    coordinator = ActiveGenerationCoordinator(operations)

    token = coordinator.start_retry("parent-execution")
    assert entered.wait(timeout=5)

    active = coordinator.active()
    assert active is not None
    assert active.token == token
    assert active.execution_id == "child-from-core"
    with pytest.raises(GenerationAlreadyActiveError):
        coordinator.start(
            OperatorGenerationRequest(
                workbook_reference=tmp_path / "workbook.xlsx",
                store="Tienda",
                assignment_date=date(2042, 1, 1),
                responsible_auditor="Auditor",
                prepared_by="Operador",
                reporting_readiness_declared=True,
                requested_variant="technical",
            ),
            cleanup=lambda: None,
        )

    assert operations.retry_calls == ["parent-execution"]
    assert operations.generation_calls == 0
    release.set()


def test_normal_generation_excludes_retry_before_retry_reaches_core(tmp_path: Path) -> None:
    entered = Event()
    release = Event()

    class Operations:
        retry_calls = 0

        def generate_operator(self, _request, *, on_execution_created):
            on_execution_created("normal-child")
            entered.set()
            release.wait(timeout=5)
            return SimpleNamespace(execution=SimpleNamespace(execution_id="normal-child"))

        def retry(self, _execution_id: str, *, technical_origin, on_execution_created):
            self.retry_calls += 1
            raise AssertionError("retry must remain excluded")

    operations = Operations()
    coordinator = ActiveGenerationCoordinator(operations)
    coordinator.start(
        OperatorGenerationRequest(
            workbook_reference=tmp_path / "workbook.xlsx",
            store="Tienda",
            assignment_date=date(2042, 1, 1),
            responsible_auditor="Auditor",
            prepared_by="Operador",
            reporting_readiness_declared=True,
            requested_variant="technical",
        ),
        cleanup=lambda: None,
    )
    assert entered.wait(timeout=5)

    with pytest.raises(GenerationAlreadyActiveError):
        coordinator.start_retry("parent")

    assert operations.retry_calls == 0
    release.set()


def test_retry_thread_start_failure_releases_shared_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    second_started = Event()

    class Operations:
        retry_calls = 0

        def retry(self, _execution_id: str, *, technical_origin, on_execution_created):
            assert technical_origin == "OPERATOR_EXPERIENCE"
            self.retry_calls += 1
            on_execution_created("retry-child")
            second_started.set()
            raise RuntimeError("synthetic completion")

    class FailingThread:
        def start(self) -> None:
            raise RuntimeError("synthetic thread start failure")

    thread_constructions = 0

    def thread_factory(*args, **kwargs):
        nonlocal thread_constructions
        thread_constructions += 1
        if thread_constructions == 1:
            return FailingThread()
        return RealThread(*args, **kwargs)

    monkeypatch.setattr(operator_web_module, "Thread", thread_factory)
    operations = Operations()
    coordinator = ActiveGenerationCoordinator(operations)

    with pytest.raises(RuntimeError, match="synthetic thread start failure"):
        coordinator.start_retry("parent")

    assert coordinator.active() is None
    assert operations.retry_calls == 0
    token = coordinator.start_retry("parent")
    assert second_started.wait(timeout=5)
    assert operations.retry_calls == 1
    assert coordinator.get(token) is not None


def test_generation_coordinator_releases_claim_when_thread_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second_started = Event()

    class Operations:
        calls = 0

        def generate_operator(self, _request, *, on_execution_created):
            self.calls += 1
            on_execution_created("second-core-created-id")
            second_started.set()
            raise RuntimeError("synthetic completion")

    class FailingThread:
        def start(self) -> None:
            raise RuntimeError("synthetic thread start failure")

    thread_constructions = 0

    def thread_factory(*args, **kwargs):
        nonlocal thread_constructions
        thread_constructions += 1
        if thread_constructions == 1:
            return FailingThread()
        return RealThread(*args, **kwargs)

    monkeypatch.setattr(operator_web_module, "Thread", thread_factory)
    operations = Operations()
    coordinator = ActiveGenerationCoordinator(operations)
    request = OperatorGenerationRequest(
        workbook_reference=tmp_path / "audit.xlsx",
        store="Tienda",
        assignment_date=date(2026, 8, 29),
        responsible_auditor="QA",
        prepared_by="QA",
        reporting_readiness_declared=True,
        requested_variant="executive",
    )

    with pytest.raises(RuntimeError, match="synthetic thread start failure"):
        coordinator.start(request, cleanup=lambda: None)

    assert coordinator.active() is None
    assert operations.calls == 0
    second_token = coordinator.start(request, cleanup=lambda: None)
    assert second_started.wait(timeout=5)
    assert operations.calls == 1
    assert coordinator.get(second_token) is not None
    for _ in range(100):
        if coordinator.active() is None:
            break
        time.sleep(0.01)
    assert coordinator.active() is None


def test_thread_start_failure_is_safe_and_cleans_http_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailingThread:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("PRIVATE synthetic thread start failure")

    monkeypatch.setattr(operator_web_module, "Thread", FailingThread)
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    staging = tmp_path / "staging"
    coordinator = ActiveGenerationCoordinator(operations)
    client = TestClient(
        create_operator_app(
            operations=operations,
            coordinator=coordinator,
            web_settings=OperatorWebSettings(
                max_upload_bytes=1024,
                staging_root=staging,
            ),
        ),
        base_url="http://127.0.0.1",
        raise_server_exceptions=False,
    )

    response = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
    )

    assert response.status_code == 500
    assert "No fue posible completar la operación" in response.text
    assert "PRIVATE" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert coordinator.active() is None
    assert operations.list_executions() == ()
    assert not tuple(staging.glob("operator-upload-*"))


def test_second_http_generation_is_rejected_before_a_second_core_call(tmp_path: Path) -> None:
    entered = Event()
    release = Event()

    class BlockingOperations:
        calls = 0

        def generate_operator(self, _request, *, on_execution_created):
            self.calls += 1
            on_execution_created("core-created-id")
            entered.set()
            release.wait(timeout=5)
            raise RuntimeError("synthetic")

    operations = BlockingOperations()
    staging = tmp_path / "staging"
    coordinator = ActiveGenerationCoordinator(operations)
    client = TestClient(
        create_operator_app(
            operations=operations,
            coordinator=coordinator,
            web_settings=OperatorWebSettings(
                max_upload_bytes=1024,
                staging_root=staging,
            ),
        ),
        base_url="http://127.0.0.1",
    )
    request = {
        "data": _valid_operator_form(),
        "files": {"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        "headers": {"Origin": "http://127.0.0.1"},
        "follow_redirects": False,
    }

    first = client.post("/audits", **request)
    assert entered.wait(timeout=5)
    active_page = client.get(first.headers["location"])
    second = client.post("/audits", **request)

    assert first.status_code == 303
    assert active_page.status_code == 200
    assert "Generando reporte" in active_page.text
    assert "Tiempo transcurrido" in active_page.text
    assert "Execution ID" in active_page.text
    assert "core-created-id" in active_page.text
    assert "porcentaje" not in active_page.text.lower()
    assert second.status_code == 409
    assert "Volver a la" in second.text
    assert operations.calls == 1
    release.set()
    for _ in range(100):
        if coordinator.active() is None:
            break
        time.sleep(0.01)
    assert coordinator.active() is None
    assert not tuple(staging.glob("operator-upload-*"))


def test_active_page_only_shows_execution_id_after_core_handshake(tmp_path: Path) -> None:
    before_handshake = Event()
    allow_handshake = Event()
    after_handshake = Event()
    release = Event()

    class DelayedHandshakeOperations:
        def generate_operator(self, _request, *, on_execution_created):
            before_handshake.set()
            allow_handshake.wait(timeout=5)
            on_execution_created("core-created-after-durable-record")
            after_handshake.set()
            release.wait(timeout=5)
            raise RuntimeError("synthetic")

    operations = DelayedHandshakeOperations()
    coordinator = ActiveGenerationCoordinator(operations)
    client = TestClient(
        create_operator_app(
            operations=operations,
            coordinator=coordinator,
            web_settings=OperatorWebSettings(
                max_upload_bytes=1024,
                staging_root=tmp_path / "staging",
            ),
        ),
        base_url="http://127.0.0.1",
    )
    started = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    assert before_handshake.wait(timeout=5)

    pending = client.get(started.headers["location"])
    assert "Execution ID" not in pending.text

    allow_handshake.set()
    assert after_handshake.wait(timeout=5)
    announced = client.get(started.headers["location"])
    assert "Execution ID" in announced.text
    assert "core-created-after-durable-record" in announced.text
    release.set()
    for _ in range(100):
        if coordinator.active() is None:
            break
        time.sleep(0.01)
    assert coordinator.active() is None


@pytest.mark.parametrize(
    ("reference", "is_link"),
    [
        ("https://example.invalid/synthetic-task", True),
        ("TASK-123", False),
        ("javascript:alert(1)", False),
        ("https://user:secret@example.invalid/task", False),
    ],
)
def test_task_reference_is_linked_only_for_safe_http_urls(
    tmp_path: Path, reference: str, is_link: bool
) -> None:
    client, _, _ = _generation_client(tmp_path)
    workbook = _build_completed_audit(tmp_path / "audit.xlsx")
    started = client.post(
        "/audits",
        data=_valid_operator_form(task_reference=reference),
        files={"workbook": ("audit.xlsx", workbook.read_bytes(), "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    detail = client.get(_wait_for_detail(client, started.headers["location"]))

    assert ("Abrir tarea" in detail.text) is is_link
    if is_link:
        assert f'href="{reference}"' in detail.text
    else:
        assert reference in detail.text


def test_background_internal_failure_is_neutral_and_cleans_staging(tmp_path: Path) -> None:
    class ExplodingOperations:
        def generate_operator(self, _request, *, on_execution_created):
            raise RuntimeError("PRIVATE C:\\storage\\secret")

    staging = tmp_path / "staging"
    client = TestClient(
        create_operator_app(
            operations=ExplodingOperations(),
            web_settings=OperatorWebSettings(
                max_upload_bytes=1024,
                staging_root=staging,
            ),
        ),
        base_url="http://127.0.0.1",
    )
    started = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    for _ in range(100):
        failed = client.get(started.headers["location"])
        if failed.status_code == 500:
            break
        time.sleep(0.01)

    assert failed.status_code == 500
    assert "No fue posible completar la operación" in failed.text
    assert "PRIVATE" not in failed.text
    assert "Traceback" not in failed.text
    assert not tuple(staging.glob("operator-upload-*"))


def test_successful_execution_detail_separates_history_from_available_artifact(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx"),
        requested_variant="technical",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(completed.execution.execution_id))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "Generación completada" in response.text
    assert "Reporte disponible" in response.text
    assert completed.execution.execution_id in response.text
    assert "Abrir reporte" in response.text
    assert "Descargar HTML" in response.text


def test_captured_failure_detail_shows_only_the_controlled_failure(tmp_path: Path) -> None:
    private_path = tmp_path / "PRIVATE" / "missing-workbook.xlsx"
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    failed = operations.generate(
        workbook_reference=private_path,
        requested_variant="technical",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(failed.execution.execution_id))

    assert response.status_code == 200
    assert "No se pudo procesar el workbook" in response.text
    assert "El workbook solicitado no está disponible." in response.text
    assert "WORKBOOK_NOT_FOUND" in response.text
    assert "Abrir reporte" not in response.text
    assert "Descargar HTML" not in response.text
    assert str(private_path) not in response.text
    assert "FileNotFoundError" not in response.text


@pytest.mark.parametrize("metadata_supplied", [False, True])
def test_retry_confirmation_is_truthful_and_creates_a_child_from_preserved_inputs(
    tmp_path: Path,
    metadata_supplied: bool,
) -> None:
    storage = tmp_path / "storage"
    original = _build_completed_audit(tmp_path / "original.xlsx")
    metadata = tmp_path / "metadata.json"
    if metadata_supplied:
        metadata.write_text('{"cliente":"Synthetic"}', encoding="utf-8")

    def failing_renderer(_report, _metadata):
        raise RuntimeError("synthetic parent renderer failure")

    parent = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "parent-for-web-retry",
        ),
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "technical": RendererComponent(
                    "synthetic.failing-renderer/1",
                    failing_renderer,
                )
            },
        ),
    ).generate(
        workbook_reference=original,
        metadata_reference=metadata if metadata_supplied else None,
        requested_variant="technical",
    )
    parent_before = ReportingPublicationPipeline(storage_root=storage).reopen(
        parent.execution.execution_id
    )
    original.unlink()
    if metadata_supplied:
        metadata.unlink()
    operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            execution_id_factory=lambda: "child-from-web-retry",
        ),
    )
    client = TestClient(
        create_operator_app(operations=operations),
        base_url="http://127.0.0.1",
    )
    parent_url = _execution_url(parent.execution.execution_id)

    detail = client.get(parent_url)
    confirmation = client.get(f"{parent_url}/retry")
    started = client.post(
        f"{parent_url}/retry",
        data={"retry_confirmed": "yes"},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    child_url = _wait_for_detail(client, started.headers["location"])
    child_id = _execution_id_from_detail_url(child_url)
    child_detail = client.get(child_url)

    assert "Reprocesar" in detail.text
    assert confirmation.status_code == 200
    assert "Se creará una nueva ejecución" in confirmation.text
    assert "insumos preservados autorizados" in confirmation.text
    assert "metadata histórica preservada" not in confirmation.text
    assert "no es una reanudación" in confirmation.text.lower()
    assert "no se editarán el workbook, la metadata ni la variante" in confirmation.text.lower()
    assert 'name="workbook"' not in confirmation.text
    assert 'name="requested_variant"' not in confirmation.text
    assert started.status_code == 303
    assert started.headers["location"].startswith("/generations/")
    assert child_id == "child-from-web-retry"
    assert child_detail.status_code == 200
    assert "Reprocesamiento de" in child_detail.text
    assert "parent-for-web-retry" in child_detail.text
    child = operations.reopen(child_id)
    assert child.execution.retry_of_execution_id == parent.execution.execution_id
    assert child.execution.requested_variant == parent.execution.requested_variant
    assert child.execution.execution_id != parent.execution.execution_id
    child_processing = (
        ReportingPublicationPipeline(storage_root=storage).reopen(child_id).processing
    )
    assert child_processing.evidence is not None
    assert child_processing.evidence.metadata_was_supplied is metadata_supplied
    if metadata_supplied:
        assert child_processing.evidence.metadata_source is not None
    else:
        assert child_processing.evidence.metadata_source is None
        assert child_processing.evidence.effective_metadata == {}
    assert (
        ReportingPublicationPipeline(storage_root=storage).reopen(parent.execution.execution_id)
        == parent_before
    )


@pytest.mark.parametrize("confirmation", [None, "", "false", "no", "0", "YES"])
def test_retry_requires_an_explicit_closed_confirmation(confirmation: str | None) -> None:
    class Operations:
        retry_calls = 0

        def get_execution_detail(self, execution_id: str):
            return _retryable_detail(execution_id)

        def retry(self, _execution_id: str, *, technical_origin, on_execution_created):
            self.retry_calls += 1
            raise AssertionError("invalid confirmation must not invoke retry")

    operations = Operations()
    client = TestClient(
        create_operator_app(operations=operations),
        base_url="http://127.0.0.1",
    )
    data = {} if confirmation is None else {"retry_confirmed": confirmation}

    response = client.post(
        f"{_execution_url('retry-parent')}/retry",
        data=data,
        headers={"Origin": "http://127.0.0.1"},
    )

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert "Confirma que deseas crear una nueva ejecución" in response.text
    assert operations.retry_calls == 0


def test_captured_failure_without_authorized_retry_has_no_retry_action() -> None:
    class Operations:
        def get_execution_detail(self, execution_id: str):
            detail = _retryable_detail(execution_id)
            return OperationalExecutionDetail(
                execution_id=detail.execution_id,
                created_at=detail.created_at,
                requested_variant=detail.requested_variant,
                outcome=detail.outcome,
                failure=detail.failure,
                last_attempted_stage=detail.last_attempted_stage,
                checkpoints=detail.checkpoints,
                retry_of_execution_id=detail.retry_of_execution_id,
                artifact_state=detail.artifact_state,
                result=detail.result,
                retry_eligibility=OperationalRetryEligibility(
                    retryable=False,
                    safe_reason="No están disponibles los datos históricos necesarios.",
                ),
            )

    client = TestClient(create_operator_app(operations=Operations()))
    parent_url = _execution_url("captured-but-not-retryable")

    detail = client.get(parent_url)
    confirmation = client.get(f"{parent_url}/retry")

    assert detail.status_code == 200
    assert "Reprocesamiento" not in detail.text
    assert confirmation.status_code == 409
    assert "Esta ejecución no puede reprocesarse" in confirmation.text


def test_retry_missing_or_corrupt_parent_is_safe_and_creates_no_child(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    missing_client = TestClient(create_operator_app(operations=operations))

    missing = missing_client.get(f"{_execution_url('missing-parent')}/retry")

    assert missing.status_code == 404
    assert operations.list_executions() == ()

    parent = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: "corrupt-parent",
    ).create_execution(technical_origin="CLI", requested_variant="technical")
    record = next((storage / "executions").glob("*.json"))
    record.write_text('{"private_path":"C:/PRIVATE/workbook.xlsx"', encoding="utf-8")
    client = TestClient(create_operator_app(operations=operations))

    corrupt = client.get(f"{_execution_url(parent.execution_id)}/retry")

    assert corrupt.status_code == 409
    assert corrupt.headers["cache-control"] == "no-store"
    assert "ya no está íntegra" in corrupt.text
    assert "PRIVATE" not in corrupt.text
    assert "Traceback" not in corrupt.text
    assert len(tuple((storage / "executions").glob("*.json"))) == 1


def test_hostile_retry_parent_uses_shared_coordinator_and_exact_durable_id() -> None:
    entered = Event()
    release = Event()
    parent_id = "../outside-storage"

    class Operations:
        retry_ids: list[str] = []

        def get_execution_detail(self, execution_id: str):
            assert execution_id == parent_id
            return _retryable_detail(execution_id)

        def retry(self, execution_id: str, *, technical_origin, on_execution_created):
            assert technical_origin == "OPERATOR_EXPERIENCE"
            self.retry_ids.append(execution_id)
            on_execution_created("child-from-hostile-parent")
            entered.set()
            release.wait(timeout=5)
            return SimpleNamespace(
                execution=SimpleNamespace(execution_id="child-from-hostile-parent")
            )

    operations = Operations()
    client = TestClient(
        create_operator_app(operations=operations),
        base_url="http://127.0.0.1",
    )
    retry_url = f"{_execution_url(parent_id)}/retry"

    first = client.post(
        retry_url,
        data={"retry_confirmed": "yes"},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    assert entered.wait(timeout=5)
    second = client.post(
        retry_url,
        data={"retry_confirmed": "yes"},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    assert first.status_code == second.status_code == 303
    assert second.headers["location"] == first.headers["location"]
    assert operations.retry_ids == [parent_id]
    assert ".." not in retry_url
    assert "outside-storage" not in first.headers["location"]
    release.set()


def test_retry_post_rejects_cross_origin_before_operations() -> None:
    class ForbiddenOperations:
        def get_execution_detail(self, _execution_id: str):
            raise AssertionError("cross-origin retry must not reach operations")

    client = TestClient(
        create_operator_app(operations=ForbiddenOperations()),
        base_url="http://127.0.0.1",
    )

    response = client.post(
        f"{_execution_url('parent')}/retry",
        data={"retry_confirmed": "yes"},
        headers={"Origin": "https://example.invalid"},
    )

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert "Solicitud no permitida" in response.text


def test_technical_captured_failure_has_a_human_title(tmp_path: Path) -> None:
    storage = tmp_path / "storage"

    def failing_renderer(_report, _metadata):
        raise RuntimeError("PRIVATE renderer exception")

    operations = ReportingOperations(
        storage_root=storage,
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "technical": RendererComponent(
                    "synthetic.failing-renderer/1",
                    failing_renderer,
                )
            },
        ),
    )
    failed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(failed.execution.execution_id))

    assert response.status_code == 200
    assert "Falló la generación del reporte" in response.text
    assert "PRIVATE renderer exception" not in response.text


def test_invalid_metadata_encoding_is_presented_as_an_input_problem(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.json"
    metadata.write_bytes(b"\xff")
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    failed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        metadata_reference=metadata,
        requested_variant="technical",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(failed.execution.execution_id))

    assert response.status_code == 200
    assert "No se pudo procesar el workbook" in response.text
    assert "METADATA_NOT_UTF8" in response.text


def test_ambiguous_extractor_failure_uses_the_neutral_title(tmp_path: Path) -> None:
    def failing_extractor(_workbook: Path):
        raise RuntimeError("PRIVATE ambiguous extractor failure")

    storage = tmp_path / "storage"
    operations = ReportingOperations(
        storage_root=storage,
        processing=ReportingProcessingPipeline(
            storage_root=storage,
            extractor=failing_extractor,
            processing_implementation_identity="synthetic.failing-extractor/1",
        ),
    )
    failed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(failed.execution.execution_id))

    assert response.status_code == 200
    assert "No fue posible completar la operación." in response.text
    assert "PRIVATE ambiguous extractor failure" not in response.text


def test_absent_outcome_is_not_presented_as_running_success_or_failure(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    ReportingProcessingPipeline(
        storage_root=storage,
        execution_id_factory=lambda: "outcome-not-recorded",
    ).execute(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
        technical_origin="CLI",
    )
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    response = client.get(_execution_url("outcome-not-recorded"))
    new_audit = client.get("/audits/new")

    assert response.status_code == 200
    assert "Sin desenlace final registrado" in response.text
    assert "Generación completada" not in response.text
    assert "No se pudo generar el reporte" not in response.text
    assert "Generación activa" not in response.text
    assert "Generación activa en este servidor" not in new_audit.text


@pytest.mark.parametrize(
    ("damage", "expected_label"),
    [("remove", "Reporte no disponible"), ("modify", "Reporte no íntegro")],
)
def test_historical_success_does_not_serve_damaged_artifact(
    tmp_path: Path, damage: str, expected_label: str
) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    publication = operations.reopen(completed.execution.execution_id)
    artifact_path = storage / publication.artifact_reference
    if damage == "remove":
        artifact_path.unlink()
    else:
        artifact_path.write_bytes(b"modified synthetic bytes")
    client = TestClient(create_operator_app(operations=operations))

    detail = client.get(_execution_url(completed.execution.execution_id))
    opened = client.get(_artifact_url(completed.execution.execution_id))
    downloaded = client.get(_artifact_url(completed.execution.execution_id, download=True))

    assert detail.status_code == 200
    assert "Generación completada" in detail.text
    assert expected_label in detail.text
    assert "Abrir reporte" not in detail.text
    assert "Descargar HTML" not in detail.text
    assert opened.status_code == 409
    assert downloaded.status_code == 409
    assert opened.headers["cache-control"] == "no-store"
    assert downloaded.headers["cache-control"] == "no-store"
    assert b"modified synthetic bytes" not in opened.content
    assert b"modified synthetic bytes" not in downloaded.content


def test_open_and_download_serve_the_exact_registered_bytes(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx"),
        requested_variant="technical",
    )
    expected = operations.read_available_artifact(completed.execution.execution_id).content
    client = TestClient(create_operator_app(operations=operations))

    opened = client.get(_artifact_url(completed.execution.execution_id))
    downloaded = client.get(_artifact_url(completed.execution.execution_id, download=True))

    assert opened.status_code == downloaded.status_code == 200
    assert opened.content == downloaded.content == expected
    assert opened.headers["cache-control"] == "no-store"
    assert downloaded.headers["cache-control"] == "no-store"
    assert opened.headers["content-type"] == "text/html; charset=utf-8"
    assert opened.headers["content-disposition"] == 'inline; filename="audit-report.html"'
    assert downloaded.headers["content-disposition"] == ('attachment; filename="audit-report.html"')


def test_each_artifact_request_rechecks_current_v4_availability(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    execution_id = completed.execution.execution_id
    publication = operations.reopen(execution_id)
    artifact_path = storage / publication.artifact_reference
    client = TestClient(create_operator_app(operations=operations))

    first_response = client.get(_artifact_url(execution_id))
    artifact_path.unlink()
    second_response = client.get(_artifact_url(execution_id))

    assert first_response.status_code == 200
    assert first_response.headers["cache-control"] == "no-store"
    assert second_response.status_code == 409
    assert second_response.headers["cache-control"] == "no-store"
    assert "Reporte no disponible" in second_response.text


def test_detail_does_not_expose_input_or_metadata_provenance(tmp_path: Path) -> None:
    private_filename = "PRIVATE-client-store.xlsx"
    private_path_fragment = "PRIVATE-metadata-location"
    metadata_secret = "PRIVATE raw metadata value"
    metadata = tmp_path / private_path_fragment / "source.json"
    metadata.parent.mkdir()
    metadata.write_text(
        '{"cliente": "PRIVATE raw metadata value", "internal_secret": "do-not-show"}',
        encoding="utf-8",
    )
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / private_filename),
        metadata_reference=metadata,
        requested_variant="executive",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(completed.execution.execution_id))

    assert response.status_code == 200
    assert private_filename not in response.text
    assert private_path_fragment not in response.text
    assert metadata_secret not in response.text
    assert "do-not-show" not in response.text
    assert str(tmp_path) not in response.text


def test_detail_preserves_warning_order_from_the_structured_result(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    operations = ReportingOperations(storage_root=storage)
    completed = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    detail = operations.get_execution_detail(completed.execution.execution_id)
    assert detail.result is not None
    expected_messages = [warning.message for warning in detail.result.warnings]
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(completed.execution.execution_id))

    positions = [response.text.index(message) for message in expected_messages]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    "execution_id",
    ["../", "../../x", "/path", r"C:\x", "a/b", r"a\b", ".", ".."],
)
def test_hostile_or_missing_execution_id_returns_only_a_safe_error(
    tmp_path: Path, execution_id: str
) -> None:
    client = TestClient(
        create_operator_app(
            operations=ReportingOperations(storage_root=tmp_path / "PRIVATE-storage")
        )
    )

    response = client.get(_execution_url(execution_id))

    assert response.status_code in {404, 409}
    assert response.headers["cache-control"] == "no-store"
    assert str(tmp_path) not in response.text
    assert "Traceback" not in response.text
    assert "FileNotFoundError" not in response.text


def test_unexpected_web_error_is_neutral_and_does_not_leak_exception_text() -> None:
    class ExplodingOperations:
        def get_execution_detail(self, _execution_id: str):
            raise RuntimeError("PRIVATE exception text C:\\PRIVATE\\storage")

    client = TestClient(
        create_operator_app(operations=ExplodingOperations()),
        raise_server_exceptions=False,
    )

    response = client.get(_execution_url("synthetic-id"))

    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"
    assert "No fue posible completar la operación." in response.text
    assert "PRIVATE exception text" not in response.text
    assert "Traceback" not in response.text


def test_detail_and_artifact_delivery_are_read_only_and_do_not_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    original_operations = ReportingOperations(storage_root=storage)
    completed = original_operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "workbook.xlsx"),
        requested_variant="technical",
    )
    execution_id = completed.execution.execution_id
    before_detail = original_operations.get_execution_detail(execution_id)
    before_list = original_operations.list_executions()
    renderer_calls = 0

    def forbidden_renderer(_report, _metadata):
        nonlocal renderer_calls
        renderer_calls += 1
        raise AssertionError("read-only web access must not render")

    def forbidden_processing(*_args, **_kwargs):
        raise AssertionError("read-only web access must not process inputs")

    def forbidden_publisher(*_args, **_kwargs):
        raise AssertionError("read-only web access must not publish artifacts")

    monkeypatch.setattr(processing_module, "extract_completed_audit", forbidden_processing)
    monkeypatch.setattr(processing_module, "normalize_reporting_metadata", forbidden_processing)

    read_only_operations = ReportingOperations(
        storage_root=storage,
        publication=ReportingPublicationPipeline(
            storage_root=storage,
            renderers={
                "technical": RendererComponent(
                    TECHNICAL_RENDERER_ID,
                    forbidden_renderer,
                )
            },
            artifact_publisher=forbidden_publisher,
        ),
    )
    client = TestClient(create_operator_app(operations=read_only_operations))

    detail = client.get(_execution_url(execution_id))
    opened = client.get(_artifact_url(execution_id))
    downloaded = client.get(_artifact_url(execution_id, download=True))

    assert detail.status_code == opened.status_code == downloaded.status_code == 200
    assert renderer_calls == 0
    assert read_only_operations.get_execution_detail(execution_id) == before_detail
    assert read_only_operations.list_executions() == before_list


def _history_facts(store: str, assignment_date: date) -> OperatorRequestFacts:
    return OperatorRequestFacts(
        store=store,
        assignment_date=assignment_date,
        responsible_auditor="SENSITIVE AUDITOR",
        prepared_by="SENSITIVE PREPARER",
        product_service="People counting demo",
        client="SENSITIVE CLIENT",
        event_date=None,
        event_start_time=None,
        event_end_time=None,
        event_timezone=None,
        reason="SENSITIVE REASON",
        declared_scope="SENSITIVE SCOPE",
        task_reference="https://tasks.example.invalid/SENSITIVE",
        reporting_readiness_declared=True,
    )


def test_history_page_is_server_rendered_allowlisted_and_links_to_detail(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "PRIVATE-storage"
    identifiers = iter(("historical", "operator-entry"))
    times = iter(
        (
            datetime(2042, 1, 1, tzinfo=UTC),
            datetime(2042, 1, 2, tzinfo=UTC),
        )
    )
    registry = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: next(identifiers),
        clock=lambda: next(times),
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        retry_of_execution_id="historical",
        operator_request=_history_facts("<Tienda Centro>", date(2042, 1, 2)),
    )
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    response = client.get("/history")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "Historial" in response.text
    assert "&lt;Tienda Centro&gt;" in response.text
    assert "2042-01-02" in response.text
    assert "Generado el" in response.text
    assert _execution_url("operator-entry") in response.text
    assert "Reprocesamiento de" in response.text
    assert "historical" in response.text
    assert "Sin tienda declarada" in response.text
    assert "Sin fecha de asignación declarada" in response.text
    assert "Sin desenlace final registrado" in response.text
    for sensitive in (
        "SENSITIVE AUDITOR",
        "SENSITIVE PREPARER",
        "SENSITIVE CLIENT",
        "SENSITIVE REASON",
        "SENSITIVE SCOPE",
        "tasks.example.invalid",
        str(storage),
    ):
        assert sensitive not in response.text


def test_history_filters_and_pagination_preserve_the_query(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    identifiers = iter(("first", "second", "third"))
    times = iter(datetime(2042, 1, day, tzinfo=UTC) for day in range(1, 7))
    registry = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: next(identifiers),
        clock=lambda: next(times),
    )
    first = registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_history_facts("Tienda Centro Uno", date(2042, 1, 1)),
    )
    second = registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_history_facts("Tienda Centro Dos", date(2042, 1, 2)),
    )
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="technical",
        operator_request=_history_facts("Tienda Norte", date(2042, 1, 3)),
    )
    registry.record_success(first.execution_id)
    registry.record_success(second.execution_id)
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    response = client.get("/history?store=centro&outcome=success&variant=executive&page=1&limit=1")

    assert response.status_code == 200
    assert "Tienda Centro Dos" in response.text
    assert "Tienda Centro Uno" not in response.text
    assert "Tienda Norte" not in response.text
    assert "store=centro" in response.text
    assert "outcome=success" in response.text
    assert "variant=executive" in response.text
    assert "limit=1" in response.text
    assert "page=2" in response.text
    second_page = client.get(
        "/history?store=centro&outcome=success&variant=executive&page=2&limit=1"
    )
    assert "Tienda Centro Uno" in second_page.text
    assert "Tienda Centro Dos" not in second_page.text


@pytest.mark.parametrize(
    "query",
    (
        "page=0",
        "page=not-a-number",
        "limit=0",
        "limit=51",
        "outcome=running",
        "variant=unknown",
    ),
)
def test_invalid_history_query_is_a_safe_html_422(tmp_path: Path, query: str) -> None:
    client = TestClient(
        create_operator_app(operations=ReportingOperations(storage_root=tmp_path / "storage"))
    )

    response = client.get(f"/history?{query}")

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert "Parámetros de historial inválidos" in response.text
    assert "Traceback" not in response.text
    assert str(tmp_path) not in response.text


def test_history_localizes_a_corrupt_entry_and_never_reads_v3_or_v4(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    identifiers = iter(("healthy", "corrupt"))
    times = iter(
        (
            datetime(2042, 1, 1, tzinfo=UTC),
            datetime(2042, 1, 2, tzinfo=UTC),
        )
    )
    registry = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: next(identifiers),
        clock=lambda: next(times),
    )
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_history_facts("Tienda Sana", date(2042, 1, 1)),
    )
    registry.create_execution(
        technical_origin="operator_web",
        requested_variant="technical",
        operator_request=_history_facts("SENSITIVE PARTIAL STORE", date(2042, 1, 2)),
    )
    corrupt_path = (
        storage / "executions" / ("id-" + urlsafe_b64encode(b"corrupt").decode("ascii") + ".json")
    )
    corrupt_path.write_text('{"store":"SENSITIVE PARTIAL STORE"', encoding="utf-8")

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
    client = TestClient(create_operator_app(operations=operations))

    response = client.get("/history")
    filtered = client.get("/history?store=Tienda+Sana&outcome=success")
    no_matches = client.get("/history?store=Tienda+Inexistente")

    assert response.status_code == 200
    assert "Tienda Sana" in response.text
    assert "Ejecución no disponible — requiere revisión técnica" in response.text
    assert "SENSITIVE PARTIAL STORE" not in response.text
    assert response.text.count("Error de procesamiento capturado") == 1
    assert filtered.status_code == 200
    assert "Ejecución no disponible — requiere revisión técnica" in filtered.text
    assert "SENSITIVE PARTIAL STORE" not in filtered.text
    assert "No hay ejecuciones que coincidan con esta consulta." in no_matches.text
    assert "Ejecuciones que requieren revisión técnica" in no_matches.text
    assert "Ejecución no disponible — requiere revisión técnica" in no_matches.text
    assert "SENSITIVE PARTIAL STORE" not in no_matches.text


def test_permanent_navigation_connects_new_audit_history_and_detail(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    registry = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: "navigation-entry",
    )
    registry.create_execution(technical_origin="CLI", requested_variant="technical")
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    new_audit = client.get("/audits/new")
    history = client.get("/history")
    detail = client.get(_execution_url("navigation-entry"))

    for response in (new_audit, history, detail):
        assert "/audits/new" in response.text
        assert "/history" in response.text


def test_history_reuses_only_the_ephemeral_active_generation_banner(tmp_path: Path) -> None:
    entered = Event()
    release = Event()

    class BlockingGeneration:
        def generate_operator(self, _request, *, on_execution_created):
            on_execution_created("core-created-id")
            entered.set()
            assert release.wait(timeout=5)
            raise RuntimeError("synthetic completion")

    coordinator = ActiveGenerationCoordinator(BlockingGeneration())
    token = coordinator.start(
        OperatorGenerationRequest(
            workbook_reference=tmp_path / "synthetic.xlsx",
            store="Tienda",
            assignment_date=date(2042, 1, 1),
            responsible_auditor="Auditor",
            prepared_by="Elaborador",
            reporting_readiness_declared=True,
            requested_variant="executive",
        ),
        cleanup=lambda: None,
    )
    assert entered.wait(timeout=5)
    client = TestClient(
        create_operator_app(
            operations=ReportingOperations(storage_root=tmp_path / "storage"),
            coordinator=coordinator,
        )
    )

    response = client.get("/history")

    assert response.status_code == 200
    assert "Hay una generación en curso" in response.text
    assert f"/generations/{token}" in response.text
    release.set()


def test_new_audit_hardening_preserves_one_linear_accessible_form(tmp_path: Path) -> None:
    client, _, _ = _generation_client(tmp_path)

    response = client.get("/audits/new")

    assert response.status_code == 200
    assert response.text.count("<h2") >= 5
    for title in (
        "1. Workbook",
        "2. Identificación",
        "3. Responsabilidades",
        "4. Contexto opcional",
        "5. Reporte y confirmación",
    ):
        assert title in response.text
    assert "Revisado por" not in response.text
    assert 'aria-current="page">Nueva auditoría' in response.text
    assert 'id="workbook-selection"' in response.text
    assert 'aria-live="polite"' in response.text
    assert 'class="button button-tertiary"' in response.text
    assert 'class="readiness-handoff"' in response.text
    assert response.text.count('class="button button-primary"') == 1


def test_form_error_summary_links_to_associated_fields(tmp_path: Path) -> None:
    client, _, _ = _generation_client(tmp_path)

    response = client.post(
        "/audits",
        data={},
        headers={"Origin": "http://127.0.0.1"},
    )

    assert response.status_code == 422
    assert 'href="#workbook"' in response.text
    assert 'href="#store"' in response.text
    assert 'href="#requested-variant"' in response.text
    assert 'id="requested-variant-error"' in response.text
    assert 'aria-describedby="requested-variant-error"' in response.text


def test_generation_uses_ephemeral_polling_without_document_refresh(tmp_path: Path) -> None:
    entered = Event()
    release = Event()

    class BlockingGeneration:
        def generate_operator(self, _request, *, on_execution_created):
            on_execution_created("polling-execution")
            entered.set()
            assert release.wait(timeout=5)
            return SimpleNamespace(execution=SimpleNamespace(execution_id="polling-execution"))

    coordinator = ActiveGenerationCoordinator(BlockingGeneration())
    client = TestClient(
        create_operator_app(
            operations=BlockingGeneration(),
            coordinator=coordinator,
            web_settings=OperatorWebSettings(
                max_upload_bytes=1024,
                staging_root=tmp_path / "staging",
            ),
        ),
        base_url="http://127.0.0.1",
    )
    started = client.post(
        "/audits",
        data=_valid_operator_form(),
        files={"workbook": ("audit.xlsx", b"synthetic", "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    assert entered.wait(timeout=5)

    page = client.get(started.headers["location"])
    poll = client.get(f"{started.headers['location']}/poll")

    assert '<meta http-equiv="refresh"' not in page.text
    assert f"{started.headers['location']}/poll" in page.text
    assert 'id="elapsed-seconds"' in page.text
    assert 'aria-current="page">Nueva auditoría' in page.text
    assert poll.status_code == 200
    assert poll.json()["state"] == "active"
    assert poll.json()["execution_id"] == "polling-execution"
    assert poll.headers["cache-control"] == "no-store"

    release.set()


def test_detail_prioritizes_store_and_separates_operational_sections(tmp_path: Path) -> None:
    client, _, _ = _generation_client(tmp_path)
    workbook = _build_completed_audit(tmp_path / "audit.xlsx")
    started = client.post(
        "/audits",
        data=_valid_operator_form(
            client="Cliente sintético",
            reason="Control programado",
            task_reference="TASK-18",
        ),
        files={"workbook": ("audit.xlsx", workbook.read_bytes(), "application/octet-stream")},
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )

    detail = client.get(_wait_for_detail(client, started.headers["location"]))

    assert detail.status_code == 200
    assert "<h1>Tienda Centro</h1>" in detail.text
    assert 'id="historical-outcome-title"' in detail.text
    assert 'id="artifact-title"' in detail.text
    assert 'class="detail-action-rail"' in detail.text
    assert 'id="responsibilities-title"' in detail.text
    assert 'id="optional-context-title"' in detail.text
    assert 'id="operational-trace-title"' in detail.text
    assert 'class="warning-disclosure"' in detail.text
    assert 'class="technical-disclosure"' in detail.text
    assert detail.text.index("Estado histórico") < detail.text.index("Resumen del resultado")
    assert detail.text.index("Resumen del resultado") < detail.text.index("Responsabilidades")


def test_historical_detail_without_store_uses_a_neutral_title(tmp_path: Path) -> None:
    operations = ReportingOperations(storage_root=tmp_path / "storage")
    execution = operations.generate(
        workbook_reference=_build_completed_audit(tmp_path / "audit.xlsx"),
        requested_variant="technical",
    )
    client = TestClient(create_operator_app(operations=operations))

    response = client.get(_execution_url(execution.execution.execution_id))

    assert response.status_code == 200
    assert "<h1>Ejecución histórica</h1>" in response.text
    assert "Sin tienda declarada" in response.text


def test_history_distinguishes_empty_library_from_filters_without_matches(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    empty = client.get("/history")

    assert "Todavía no hay ejecuciones en el historial" in empty.text

    corrupt = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: "corrupt-only-history",
    ).create_execution(technical_origin="CLI", requested_variant="technical")
    corrupt_path = (
        storage
        / "executions"
        / ("id-" + urlsafe_b64encode(corrupt.execution_id.encode()).decode("ascii") + ".json")
    )
    corrupt_path.write_text('{"execution_id":', encoding="utf-8")

    corrupt_only = client.get("/history")

    assert "No hay ejecuciones verificables en el historial" in corrupt_only.text
    assert "Ejecuciones que requieren revisión técnica" in corrupt_only.text
    assert "Todavía no hay ejecuciones en el historial" not in corrupt_only.text

    ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: "existing-history",
    ).create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_history_facts("Tienda Existente", date(2042, 1, 1)),
    )
    filtered = client.get("/history?store=No+Coincide")

    assert "No hay resultados para los filtros aplicados" in filtered.text
    assert "Todavía no hay ejecuciones en el historial" not in filtered.text


def test_history_uses_compact_rows_with_mobile_card_semantics(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: "responsive-history",
    ).create_execution(
        technical_origin="operator_web",
        requested_variant="executive",
        operator_request=_history_facts("Tienda Responsive", date(2042, 1, 1)),
    )
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    history = client.get("/history")
    css = client.get("/static/operator.css")

    assert 'class="history-entry history-row"' in history.text
    assert 'class="history-primary"' in history.text
    assert 'class="history-secondary"' in history.text
    assert "@media" in css.text
    assert ".history-row" in css.text
    assert ".detail-layout" in css.text


def test_operator_styles_and_documents_have_valid_leading_tokens(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    execution = ReportingExecutionRegistry(
        archive_root=storage,
        execution_id_factory=lambda: "valid-document-leading-token",
    ).create_execution(technical_origin="CLI", requested_variant="technical")
    client = TestClient(create_operator_app(operations=ReportingOperations(storage_root=storage)))

    detail = client.get(_execution_url(execution.execution_id))
    history = client.get("/history")
    css = client.get("/static/operator.css")

    assert history.text.startswith("<!doctype html>")
    assert detail.text.startswith("<!doctype html>")
    assert css.text.startswith(":root {")
    assert not css.text.startswith("+")


def test_key_operator_pages_have_unique_ids_resolved_error_references_and_focus_styles(
    tmp_path: Path,
) -> None:
    client, _, _ = _generation_client(tmp_path)
    invalid_form = client.post(
        "/audits",
        data={},
        headers={"Origin": "http://127.0.0.1"},
    )
    history = client.get("/history")
    css = client.get("/static/operator.css")

    for response in (invalid_form, history):
        parser = _AccessibilityParser()
        parser.feed(response.text)
        assert len(parser.ids) == len(set(parser.ids))
        assert set(parser.described_by) <= set(parser.ids)

    assert 'aria-current="page">Historial' in history.text
    assert "select:focus-visible" in css.text
    assert "prefers-reduced-motion: reduce" in css.text
    assert "min-height: 2.75rem" in css.text


def test_new_audit_form_supports_optional_executive_summary(tmp_path: Path) -> None:
    client, operations, _ = _generation_client(tmp_path)
    response = client.get("/audits/new")
    assert response.status_code == 200
    assert 'name="executive_summary"' in response.text

    workbook = _build_completed_audit(tmp_path / "audit.xlsx")
    form_data = _valid_operator_form(executive_summary="Síntesis personalizada del auditor.")
    post_res = client.post(
        "/audits",
        data=form_data,
        files={
            "workbook": (
                "audit.xlsx",
                workbook.read_bytes(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    assert post_res.status_code == 303
    detail_url = _wait_for_detail(client, post_res.headers["location"])
    execution_id = _execution_id_from_detail_url(detail_url)

    registry = ReportingExecutionRegistry(archive_root=tmp_path / "storage")
    execution = registry.get_execution(execution_id)
    assert execution.operator_request is not None
    assert execution.operator_request.executive_summary == "Síntesis personalizada del auditor."
    processing = (
        ReportingPublicationPipeline(storage_root=tmp_path / "storage")
        .reopen(execution_id)
        .processing
    )
    assert processing.evidence is not None
    assert (
        processing.evidence.effective_metadata.get("resumen ejecutivo")
        == "Síntesis personalizada del auditor."
    )


def test_new_audit_form_supports_visual_evidence_upload(tmp_path: Path) -> None:
    client, operations, _ = _generation_client(tmp_path)
    response = client.get("/audits/new")
    assert response.status_code == 200
    assert 'name="evidence_images"' in response.text
    assert 'name="evidence_titles"' in response.text
    assert 'name="evidence_descriptions"' in response.text

    workbook = _build_completed_audit(tmp_path / "audit.xlsx")
    form_data = _valid_operator_form()
    form_data.update(
        {
            "evidence_titles": "DEMO-SENSOR-A-ZONE-01",
            "evidence_timestamps": "2026-08-18 16:00:38",
            "evidence_descriptions": "Caja AA: pérdida de track al superar zona.",
        }
    )
    post_res = client.post(
        "/audits",
        data=form_data,
        files=[
            (
                "workbook",
                (
                    "audit.xlsx",
                    workbook.read_bytes(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            ),
            (
                "evidence_images",
                (
                    "camera1.png",
                    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82",
                    "image/png",
                ),
            ),
        ],
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    assert post_res.status_code == 303
    detail_url = _wait_for_detail(client, post_res.headers["location"])
    execution_id = _execution_id_from_detail_url(detail_url)

    registry = ReportingExecutionRegistry(archive_root=tmp_path / "storage")
    execution = registry.get_execution(execution_id)
    assert execution.operator_request is not None
    assert execution.operator_request.visual_evidence is not None
    assert "DEMO-SENSOR-A-ZONE-01" in execution.operator_request.visual_evidence
    assert "data:image/png;base64," in execution.operator_request.visual_evidence

    processing = (
        ReportingPublicationPipeline(storage_root=tmp_path / "storage")
        .reopen(execution_id)
        .processing
    )
    assert processing.evidence is not None
    assert "DEMO-SENSOR-A-ZONE-01" in processing.evidence.effective_metadata.get(
        "evidencia visual", ""
    )
