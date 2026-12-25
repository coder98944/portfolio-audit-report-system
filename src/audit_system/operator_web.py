"""Thin local web adapter over safe ReportingOperations interfaces."""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from base64 import b64decode, b64encode, urlsafe_b64encode
from binascii import Error as BinasciiError
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from threading import Lock, Thread
from typing import Annotated
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from audit_system.operator_generation import (
    OPERATOR_TECHNICAL_ORIGIN,
    InvalidOperatorGenerationRequest,
    OperatorEventPeriod,
    OperatorGenerationRequest,
)
from audit_system.reporting_execution import (
    ExecutionHistoryEntry,
    ExecutionHistoryQuery,
    ExecutionNotFoundError,
    HistoricalOutcomeFilter,
    InvalidHistoryQueryError,
    ReportingExecutionError,
)
from audit_system.reporting_operations import (
    OperationalExecutionDetail,
    OperationalExecutionView,
    OperationalRetryEligibility,
    ReportingOperations,
    ReportingOperationsError,
)
from audit_system.reporting_processing import ReportingProcessingError
from audit_system.reporting_publication import (
    ArtifactCurrentState,
    ArtifactNotAvailableError,
    ReportingPublicationError,
)

_WEB_ROOT = Path(__file__).with_name("operator_web")
_TEMPLATES = Jinja2Templates(directory=_WEB_ROOT / "templates")
_INPUT_FAILURE_CATEGORIES = frozenset(
    {
        "WORKBOOK_NOT_FOUND",
        "WORKBOOK_ACCESS_DENIED",
        "WORKBOOK_HASH_FAILURE",
        "WORKBOOK_PRESERVATION_FAILURE",
        "METADATA_NOT_FOUND",
        "METADATA_ACCESS_DENIED",
        "METADATA_HASH_FAILURE",
        "METADATA_PRESERVATION_FAILURE",
        "METADATA_INVALID_JSON",
        "METADATA_NOT_UTF8",
        "METADATA_TOP_LEVEL_INVALID",
    }
)
_TECHNICAL_FAILURE_CATEGORIES = frozenset(
    {
        "PROCESSING_EVIDENCE_INITIALIZATION_FAILURE",
        "PROCESSING_EVIDENCE_REGISTRATION_FAILURE",
        "RESULT_PERSISTENCE_FAILURE",
        "RENDERER_UNSUPPORTED",
        "RENDERER_FAILURE",
        "ARTIFACT_STAGING_FAILURE",
        "ARTIFACT_HASHING_FAILURE",
        "ARTIFACT_PUBLICATION_COLLISION",
        "ARTIFACT_PUBLICATION_FAILURE",
        "ARTIFACT_REGISTRATION_FAILURE",
        "ARTIFACT_REGISTRATION_DURABILITY_FAILURE",
        "PUBLICATION_EVIDENCE_INITIALIZATION_FAILURE",
        "PUBLICATION_EVIDENCE_INITIALIZATION_DURABILITY_FAILURE",
        "PUBLICATION_EVIDENCE_REGISTRATION_FAILURE",
        "PUBLICATION_EVIDENCE_DURABILITY_FAILURE",
        "LIFECYCLE_REGISTRATION_FAILURE",
    }
)


class InvalidExecutionIdWebToken(ValueError):
    """Raised when a web token cannot represent one complete V1 execution ID."""


@dataclass(frozen=True, slots=True)
class ExecutionIdWebToken:
    """URL-safe transport for an opaque durable execution ID."""

    value: str

    @classmethod
    def from_execution_id(cls, execution_id: str) -> ExecutionIdWebToken:
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise InvalidExecutionIdWebToken("Execution ID must be non-blank text.")
        encoded = urlsafe_b64encode(execution_id.encode("utf-8")).decode("ascii").rstrip("=")
        return cls(encoded)

    def to_execution_id(self) -> str:
        try:
            encoded = self.value.encode("ascii")
        except UnicodeEncodeError as error:
            raise InvalidExecutionIdWebToken("Execution token is malformed.") from error
        if not encoded or any(
            character not in b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            for character in encoded
        ):
            raise InvalidExecutionIdWebToken("Execution token is malformed.")
        padding = b"=" * (-len(encoded) % 4)
        try:
            execution_id = b64decode(
                encoded + padding,
                altchars=b"-_",
                validate=True,
            ).decode("utf-8")
        except (BinasciiError, UnicodeDecodeError, ValueError) as error:
            raise InvalidExecutionIdWebToken("Execution token is malformed.") from error
        if not execution_id.strip() or self.from_execution_id(execution_id).value != self.value:
            raise InvalidExecutionIdWebToken("Execution token is malformed.")
        return execution_id


_MULTIPART_OVERHEAD_BYTES = 64 * 1024
_EXPLICIT_CONFIRMATION_VALUE = "yes"


class _RequestBodyTooLarge(Exception):
    pass


class _BoundedAuditUploadMiddleware:
    """Bound the upload stream before multipart parsing can consume it."""

    def __init__(self, app: ASGIApp, *, max_body_bytes: int) -> None:
        self._app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/audits":
            await self._app(scope, receive, send)
            return

        received_bytes = 0
        too_large = False
        response_messages: list[Message] = []

        async def bounded_receive() -> Message:
            nonlocal received_bytes, too_large
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self._max_body_bytes:
                    too_large = True
                    raise _RequestBodyTooLarge
            return message

        async def buffered_send(message: Message) -> None:
            response_messages.append(message)

        try:
            await self._app(scope, bounded_receive, buffered_send)
        except _RequestBodyTooLarge:
            too_large = True

        if too_large:
            response = HTMLResponse(
                status_code=413,
                content=(
                    '<!doctype html><html lang="es"><body>'
                    "<h1>Workbook demasiado grande</h1>"
                    "<p>El workbook supera el límite configurado para esta instalación.</p>"
                    "</body></html>"
                ),
                headers={"Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return

        for message in response_messages:
            await send(message)


@dataclass(frozen=True, slots=True)
class OperatorWebSettings:
    """Explicit installation settings for generation-capable web applications."""

    max_upload_bytes: int
    staging_root: Path

    def __post_init__(self) -> None:
        if self.max_upload_bytes <= 0:
            raise ValueError("max_upload_bytes must be positive")


@dataclass(frozen=True, slots=True)
class GenerationSnapshot:
    token: str
    started_at: datetime
    execution_id: str | None
    completed: bool
    failed_before_execution: bool


class GenerationAlreadyActiveError(RuntimeError):
    """Raised before core invocation when this process already has active work."""


class _UploadTooLargeError(ValueError):
    pass


@dataclass(slots=True)
class _GenerationState:
    token: str
    started_at: datetime
    execution_id: str | None = None
    completed: bool = False
    failed_before_execution: bool = False


class ActiveGenerationCoordinator:
    """One-process, one-task projection that never becomes durable lifecycle."""

    def __init__(self, operations: ReportingOperations) -> None:
        self._operations = operations
        self._lock = Lock()
        self._state: _GenerationState | None = None

    def start(self, request: OperatorGenerationRequest, *, cleanup: Callable[[], None]) -> str:
        return self._start(
            operation=lambda on_execution_created: self._operations.generate_operator(
                request,
                on_execution_created=on_execution_created,
            ),
            cleanup=cleanup,
        )

    def start_retry(self, parent_execution_id: str) -> str:
        """Start one core-owned retry under the existing process-local exclusion."""

        return self._start(
            operation=lambda on_execution_created: self._operations.retry(
                parent_execution_id,
                technical_origin=OPERATOR_TECHNICAL_ORIGIN,
                on_execution_created=on_execution_created,
            ),
            cleanup=lambda: None,
        )

    def _start(
        self,
        *,
        operation: Callable[[Callable[[str], None]], OperationalExecutionView],
        cleanup: Callable[[], None],
    ) -> str:
        with self._lock:
            if self._state is not None and not self._state.completed:
                raise GenerationAlreadyActiveError("a generation is already active")
            token = uuid.uuid4().hex
            self._state = _GenerationState(token=token, started_at=datetime.now(UTC))
            thread = Thread(
                target=self._run,
                args=(token, operation, cleanup),
                name="operator-report-generation",
                daemon=True,
            )
            try:
                thread.start()
            except BaseException:
                self._state = None
                raise
            return token

    def active(self) -> GenerationSnapshot | None:
        with self._lock:
            if self._state is None or self._state.completed:
                return None
            return _snapshot(self._state)

    def get(self, token: str) -> GenerationSnapshot | None:
        with self._lock:
            if self._state is None or self._state.token != token:
                return None
            return _snapshot(self._state)

    def _run(
        self,
        token: str,
        operation: Callable[[Callable[[str], None]], OperationalExecutionView],
        cleanup: Callable[[], None],
    ) -> None:
        try:
            result = operation(lambda execution_id: self._record_execution_id(token, execution_id))
            self._finish(token, result)
        except Exception:
            with self._lock:
                if self._state is not None and self._state.token == token:
                    self._state.failed_before_execution = self._state.execution_id is None
                    self._state.completed = True
        finally:
            cleanup()

    def _record_execution_id(self, token: str, execution_id: str) -> None:
        with self._lock:
            if self._state is None or self._state.token != token:
                raise RuntimeError("generation state is no longer current")
            if self._state.execution_id is not None:
                raise RuntimeError("execution id was already announced")
            self._state.execution_id = execution_id

    def _finish(self, token: str, result: OperationalExecutionView) -> None:
        invalid_handshake = False
        with self._lock:
            if self._state is None or self._state.token != token:
                return
            if self._state.execution_id is None:
                invalid_handshake = True
            elif self._state.execution_id != result.execution.execution_id:
                invalid_handshake = True
            else:
                self._state.completed = True
        if invalid_handshake:
            raise RuntimeError("core result contradicts the execution id handshake")


def create_operator_app(
    *,
    operations: ReportingOperations,
    web_settings: OperatorWebSettings | None = None,
    coordinator: ActiveGenerationCoordinator | None = None,
) -> FastAPI:
    """Create the minimal Operator Experience adapter for one operations facade."""

    app = FastAPI(title="Operator Experience")
    generation = coordinator or ActiveGenerationCoordinator(operations)
    app.mount("/static", StaticFiles(directory=_WEB_ROOT / "static"), name="static")
    if web_settings is not None:
        app.add_middleware(
            _BoundedAuditUploadMiddleware,
            max_body_bytes=_max_request_body_bytes(web_settings),
        )

    @app.middleware("http")
    async def prevent_stale_operator_responses(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.method == "POST" and request.url.path == "/audits":
            rejected = _validate_generation_transport(request, web_settings)
            if rejected is not None:
                rejected.headers["Cache-Control"] = "no-store"
                return rejected
        elif request.method == "POST" and request.url.path.endswith("/retry"):
            rejected = _validate_local_mutation(request)
            if rejected is not None:
                rejected.headers["Cache-Control"] = "no-store"
                return rejected
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, _error: Exception) -> Response:
        return _error_response(
            request,
            status_code=500,
            title="No fue posible completar la operación.",
            message="Intenta nuevamente o solicita revisión técnica.",
        )

    @app.get("/operator-instance", response_class=JSONResponse)
    def operator_instance() -> dict[str, str | int]:
        """Identify this local app without exposing installation configuration."""

        return {"application": "audit-report-operator-experience", "protocol": 1}

    @app.get("/audits/new", response_class=HTMLResponse)
    def new_audit(request: Request) -> Response:
        return _new_audit_response(
            request,
            active=generation.active(),
            values={"assignment_date": date.today().isoformat(), "requested_variant": "executive"},
            errors={},
        )

    @app.post("/audits", response_class=HTMLResponse)
    def create_audit(
        request: Request,
        workbook: Annotated[list[UploadFile] | None, File()] = None,
        store: str | None = Form(default=None),
        assignment_date: str | None = Form(default=None),
        assignment_date_confirmed: str | None = Form(default=None),
        responsible_auditor: str | None = Form(default=None),
        prepared_by: str | None = Form(default=None),
        client: str | None = Form(default=None),
        event_date: str | None = Form(default=None),
        event_start_time: str | None = Form(default=None),
        event_end_time: str | None = Form(default=None),
        event_timezone: str | None = Form(default=None),
        reason: str | None = Form(default=None),
        declared_scope: str | None = Form(default=None),
        task_reference: str | None = Form(default=None),
        executive_summary: str | None = Form(default=None),
        requested_variant: str | None = Form(default=None),
        reporting_readiness_declared: str | None = Form(default=None),
        visual_evidence: str | None = Form(default=None),
        evidence_images: Annotated[list[UploadFile] | None, File()] = None,
        evidence_titles: Annotated[list[str] | None, Form()] = None,
        evidence_timestamps: Annotated[list[str] | None, Form()] = None,
        evidence_descriptions: Annotated[list[str] | None, Form()] = None,
    ) -> Response:
        titles = (
            [evidence_titles]
            if isinstance(evidence_titles, str)
            else (list(evidence_titles) if evidence_titles else [])
        )
        timestamps = (
            [evidence_timestamps]
            if isinstance(evidence_timestamps, str)
            else (list(evidence_timestamps) if evidence_timestamps else [])
        )
        descriptions = (
            [evidence_descriptions]
            if isinstance(evidence_descriptions, str)
            else (list(evidence_descriptions) if evidence_descriptions else [])
        )
        images = (
            [evidence_images]
            if isinstance(evidence_images, UploadFile)
            else (list(evidence_images) if evidence_images else [])
        )
        processed_evidences: list[dict[str, str]] = []
        for idx, img in enumerate(images):
            if not getattr(img, "filename", None):
                continue
            content = img.file.read()
            if not content:
                continue
            suffix = Path(img.filename).suffix.lower()
            mime = "image/png" if suffix == ".png" else "image/jpeg"
            b64_str = b64encode(content).decode("ascii")
            data_uri = f"data:{mime};base64,{b64_str}"
            title = titles[idx] if idx < len(titles) else ""
            timestamp = timestamps[idx] if idx < len(timestamps) else ""
            desc = descriptions[idx] if idx < len(descriptions) else ""
            processed_evidences.append(
                {
                    "image_data_uri": data_uri,
                    "title": title.strip(),
                    "timestamp": timestamp.strip(),
                    "description": desc.strip(),
                }
            )

        if processed_evidences:
            serialized_evidence = json.dumps(processed_evidences, ensure_ascii=False)
        elif visual_evidence and visual_evidence.strip():
            serialized_evidence = visual_evidence.strip()
        else:
            serialized_evidence = ""

        values = {
            "store": store or "",
            "assignment_date": assignment_date or "",
            "responsible_auditor": responsible_auditor or "",
            "prepared_by": prepared_by or "",
            "client": client or "",
            "event_date": event_date or "",
            "event_start_time": event_start_time or "",
            "event_end_time": event_end_time or "",
            "event_timezone": event_timezone or "",
            "reason": reason or "",
            "declared_scope": declared_scope or "",
            "task_reference": task_reference or "",
            "executive_summary": executive_summary or "",
            "visual_evidence": serialized_evidence,
            "requested_variant": requested_variant or "executive",
            "assignment_date_confirmed": (
                _EXPLICIT_CONFIRMATION_VALUE
                if _is_explicit_confirmation(assignment_date_confirmed)
                else ""
            ),
            "reporting_readiness_declared": (
                _EXPLICIT_CONFIRMATION_VALUE
                if _is_explicit_confirmation(reporting_readiness_declared)
                else ""
            ),
        }
        errors = _form_errors(
            workbook=workbook or [],
            store=store,
            assignment_date=assignment_date,
            assignment_date_confirmed=assignment_date_confirmed,
            responsible_auditor=responsible_auditor,
            prepared_by=prepared_by,
            requested_variant=requested_variant,
            reporting_readiness_declared=reporting_readiness_declared,
        )
        if errors:
            return _new_audit_response(
                request, active=generation.active(), values=values, errors=errors, status_code=422
            )
        assert web_settings is not None
        try:
            assert workbook is not None
            staged_path, cleanup = _stage_workbook(
                workbook[0],
                staging_root=web_settings.staging_root,
                max_upload_bytes=web_settings.max_upload_bytes,
            )
        except _UploadTooLargeError:
            errors = {"workbook": "El workbook supera el límite configurado."}
            return _new_audit_response(
                request, active=generation.active(), values=values, errors=errors, status_code=413
            )
        except ValueError as error:
            errors = {"workbook": str(error)}
            return _new_audit_response(
                request, active=generation.active(), values=values, errors=errors, status_code=422
            )
        try:
            operator_request = _operator_request_from_form(
                workbook_reference=staged_path,
                values=values,
                assignment_date_confirmed=assignment_date_confirmed,
                reporting_readiness_declared=reporting_readiness_declared,
            )
            token = generation.start(operator_request, cleanup=cleanup)
        except GenerationAlreadyActiveError:
            cleanup()
            active = generation.active()
            return _new_audit_response(
                request,
                active=active,
                values=values,
                errors={"generation": "Hay una generación en curso."},
                status_code=409,
            )
        except (InvalidOperatorGenerationRequest, ValueError):
            cleanup()
            return _new_audit_response(
                request,
                active=generation.active(),
                values=values,
                errors={"form": "Revisa los datos declarados antes de generar."},
                status_code=422,
            )
        except Exception:
            cleanup()
            raise
        return RedirectResponse(url=f"/generations/{token}", status_code=303)

    @app.get("/generations/{token}", response_class=HTMLResponse)
    def generation_status(request: Request, token: str) -> Response:
        snapshot = generation.get(token)
        if snapshot is None:
            return _error_response(
                request,
                status_code=404,
                title="Generación no disponible",
                message="No existe una generación activa con ese identificador local.",
            )
        if snapshot.completed and snapshot.execution_id is not None:
            execution_token = ExecutionIdWebToken.from_execution_id(snapshot.execution_id)
            return RedirectResponse(url=f"/executions/{execution_token.value}", status_code=303)
        if snapshot.completed:
            return _error_response(
                request,
                status_code=500,
                title="No fue posible completar la operación.",
                message="Intenta nuevamente o solicita revisión técnica.",
            )
        elapsed_seconds = max(0, int((datetime.now(UTC) - snapshot.started_at).total_seconds()))
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="generation_active.html",
            context={"snapshot": snapshot, "elapsed_seconds": elapsed_seconds},
        )

    @app.get("/generations/{token}/poll", response_class=JSONResponse)
    def generation_poll(token: str) -> Response:
        snapshot = generation.get(token)
        if snapshot is None:
            return JSONResponse(
                status_code=404,
                content={"state": "unavailable", "message": "Generación no disponible."},
            )
        elapsed_seconds = max(0, int((datetime.now(UTC) - snapshot.started_at).total_seconds()))
        if snapshot.completed and snapshot.execution_id is not None:
            execution_token = ExecutionIdWebToken.from_execution_id(snapshot.execution_id)
            return JSONResponse(
                content={
                    "state": "complete",
                    "elapsed_seconds": elapsed_seconds,
                    "redirect_url": f"/executions/{execution_token.value}",
                }
            )
        if snapshot.completed:
            return JSONResponse(
                content={
                    "state": "failed",
                    "elapsed_seconds": elapsed_seconds,
                    "redirect_url": f"/generations/{token}",
                }
            )
        return JSONResponse(
            content={
                "state": "active",
                "elapsed_seconds": elapsed_seconds,
                "execution_id": snapshot.execution_id,
            }
        )

    @app.get("/history", response_class=HTMLResponse)
    def execution_history(
        request: Request,
        store: str | None = None,
        outcome: str | None = None,
        variant: str | None = None,
        page: str = "1",
        limit: str = "20",
    ) -> Response:
        try:
            history_query = _execution_history_query(
                store=store,
                outcome=outcome,
                variant=variant,
                page=page,
                limit=limit,
            )
            history_page = operations.query_execution_history(history_query)
        except InvalidHistoryQueryError:
            return _error_response(
                request,
                status_code=422,
                title="Parámetros de historial inválidos",
                message="Revisa la búsqueda, los filtros y la página solicitada.",
            )
        rows = tuple(
            {
                "item": item,
                "execution_token": ExecutionIdWebToken.from_execution_id(item.execution_id).value,
                "outcome_label": _history_outcome_label(item),
                "variant_label": _variant_label(item.requested_variant),
            }
            for item in history_page.items
        )
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="execution_history.html",
            context={
                "active": generation.active(),
                "history_page": history_page,
                "rows": rows,
                "corrupt_entries": history_page.corrupt_entries,
                "filters": {
                    "store": history_query.store_query or "",
                    "outcome": history_query.outcome.value if history_query.outcome else "",
                    "variant": history_query.requested_variant or "",
                    "limit": history_query.limit,
                },
                "previous_url": (
                    _execution_history_url(history_query, history_page.page - 1)
                    if history_page.has_previous
                    else None
                ),
                "next_url": (
                    _execution_history_url(history_query, history_page.page + 1)
                    if history_page.has_next
                    else None
                ),
                "has_filters": bool(
                    history_query.store_query
                    or history_query.outcome
                    or history_query.requested_variant
                ),
            },
        )

    @app.get("/executions/{execution_token}", response_class=HTMLResponse)
    def execution_detail(request: Request, execution_token: str) -> Response:
        try:
            execution_id = ExecutionIdWebToken(execution_token).to_execution_id()
        except InvalidExecutionIdWebToken:
            return _invalid_execution_token_response(request)
        try:
            detail = operations.get_execution_detail(execution_id)
        except ExecutionNotFoundError:
            return _error_response(
                request,
                status_code=404,
                title="Ejecución no encontrada",
                message="No existe una ejecución disponible con ese identificador.",
            )
        except (
            ReportingExecutionError,
            ReportingProcessingError,
            ReportingPublicationError,
            ReportingOperationsError,
        ):
            return _error_response(
                request,
                status_code=409,
                title="La ejecución histórica ya no está íntegra",
                message=(
                    "La ejecución existe, pero uno o más elementos necesarios no están "
                    "disponibles o no son íntegros."
                ),
            )
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="execution_detail.html",
            context={
                "detail": detail,
                "outcome_label": _outcome_label(detail),
                "variant_label": _variant_label(detail.requested_variant),
                "failure_title": _failure_title(detail),
                "can_start_new_generation": (_is_operator_input_failure(detail)),
                "artifact_label": _artifact_label(detail.artifact_state),
                "artifact_available": (detail.artifact_state is ArtifactCurrentState.AVAILABLE),
                "retry_eligibility": detail.retry_eligibility,
                "execution_token": execution_token,
            },
        )

    @app.get("/executions/{execution_token}/retry", response_class=HTMLResponse)
    def retry_confirmation(request: Request, execution_token: str) -> Response:
        decoded = _decode_execution_token(request, execution_token)
        if isinstance(decoded, Response):
            return decoded
        detail = _retry_parent_detail(request, operations, decoded)
        if isinstance(detail, Response):
            return detail
        if not detail.retry_eligibility.retryable:
            return _retry_not_allowed_response(request, detail.retry_eligibility)
        return _retry_confirmation_response(
            request,
            detail=detail,
            execution_token=execution_token,
        )

    @app.post("/executions/{execution_token}/retry", response_class=HTMLResponse)
    def retry_execution(
        request: Request,
        execution_token: str,
        retry_confirmed: str | None = Form(default=None),
    ) -> Response:
        decoded = _decode_execution_token(request, execution_token)
        if isinstance(decoded, Response):
            return decoded
        detail = _retry_parent_detail(request, operations, decoded)
        if isinstance(detail, Response):
            return detail
        if not detail.retry_eligibility.retryable:
            return _retry_not_allowed_response(request, detail.retry_eligibility)
        if not _is_explicit_confirmation(retry_confirmed):
            return _retry_confirmation_response(
                request,
                detail=detail,
                execution_token=execution_token,
                error="Confirma que deseas crear una nueva ejecución.",
                status_code=422,
            )
        try:
            token = generation.start_retry(decoded)
        except GenerationAlreadyActiveError:
            active = generation.active()
            if active is not None:
                return RedirectResponse(url=f"/generations/{active.token}", status_code=303)
            return _error_response(
                request,
                status_code=409,
                title="Hay una generación en curso",
                message="Vuelve a la generación activa antes de iniciar otra operación.",
            )
        return RedirectResponse(url=f"/generations/{token}", status_code=303)

    @app.get("/executions/{execution_token}/artifact")
    def open_artifact(request: Request, execution_token: str) -> Response:
        try:
            execution_id = ExecutionIdWebToken(execution_token).to_execution_id()
        except InvalidExecutionIdWebToken:
            return _invalid_execution_token_response(request)
        return _artifact_response(request, operations, execution_id, disposition="inline")

    @app.get("/executions/{execution_token}/artifact/download")
    def download_artifact(request: Request, execution_token: str) -> Response:
        try:
            execution_id = ExecutionIdWebToken(execution_token).to_execution_id()
        except InvalidExecutionIdWebToken:
            return _invalid_execution_token_response(request)
        return _artifact_response(request, operations, execution_id, disposition="attachment")

    return app


def _snapshot(state: _GenerationState) -> GenerationSnapshot:
    return GenerationSnapshot(
        token=state.token,
        started_at=state.started_at,
        execution_id=state.execution_id,
        completed=state.completed,
        failed_before_execution=state.failed_before_execution,
    )


def _validate_generation_transport(
    request: Request, settings: OperatorWebSettings | None
) -> Response | None:
    if settings is None:
        return _error_response(
            request,
            status_code=503,
            title="Generación no configurada",
            message="Esta instalación no tiene configurada la carga de workbooks.",
        )
    rejected = _validate_local_mutation(request)
    if rejected is not None:
        return rejected
    raw_length = request.headers.get("content-length")
    if raw_length is None:
        return None
    try:
        content_length = int(raw_length)
    except ValueError:
        content_length = -1
    if content_length < 0 or content_length > _max_request_body_bytes(settings):
        return _error_response(
            request,
            status_code=413,
            title="Workbook demasiado grande",
            message="El workbook supera el límite configurado para esta instalación.",
        )
    return None


def _validate_local_mutation(request: Request) -> Response | None:
    if request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return _error_response(
            request,
            status_code=403,
            title="Solicitud no permitida",
            message="La generación solo está disponible desde la instancia local.",
        )
    expected_origin = f"{request.url.scheme}://{request.url.netloc}"
    if request.headers.get("origin") != expected_origin:
        return _error_response(
            request,
            status_code=403,
            title="Solicitud no permitida",
            message="La generación solo puede iniciarse desde esta aplicación local.",
        )
    return None


def _max_request_body_bytes(settings: OperatorWebSettings) -> int:
    return settings.max_upload_bytes + _MULTIPART_OVERHEAD_BYTES


def _form_errors(
    *,
    workbook: list[UploadFile],
    store: str | None,
    assignment_date: str | None,
    assignment_date_confirmed: str | None,
    responsible_auditor: str | None,
    prepared_by: str | None,
    requested_variant: str | None,
    reporting_readiness_declared: str | None,
) -> dict[str, str]:
    errors: dict[str, str] = {}
    if len(workbook) != 1 or not workbook[0].filename:
        errors["workbook"] = "Selecciona un único workbook de auditoría."
    elif Path(workbook[0].filename).suffix.lower() != ".xlsx":
        errors["workbook"] = "Selecciona un workbook de auditoría en formato .xlsx."
    for name, value, message in (
        ("store", store, "Indica la tienda auditada."),
        ("assignment_date", assignment_date, "Indica la fecha de asignación."),
        ("responsible_auditor", responsible_auditor, "Indica el auditor responsable."),
        ("prepared_by", prepared_by, "Indica quién elabora el informe."),
    ):
        if value is None or not value.strip():
            errors[name] = message
    if assignment_date:
        try:
            date.fromisoformat(assignment_date)
        except ValueError:
            errors["assignment_date"] = "Usa una fecha de asignación válida."
    if not _is_explicit_confirmation(assignment_date_confirmed):
        errors["assignment_date_confirmed"] = "Confirma la fecha de asignación."
    if requested_variant not in {"executive", "technical"}:
        errors["requested_variant"] = "Selecciona un tipo de reporte válido."
    if not _is_explicit_confirmation(reporting_readiness_declared):
        errors["reporting_readiness_declared"] = (
            "Confirma que el workbook está listo para generar el informe."
        )
    return errors


def _operator_request_from_form(
    *,
    workbook_reference: Path,
    values: dict[str, str],
    assignment_date_confirmed: str | None,
    reporting_readiness_declared: str | None,
) -> OperatorGenerationRequest:
    _require_explicit_confirmation(assignment_date_confirmed)
    readiness_declared = _require_explicit_confirmation(reporting_readiness_declared)
    event_period = None
    if any(
        values[key]
        for key in ("event_date", "event_start_time", "event_end_time", "event_timezone")
    ):
        event_period = OperatorEventPeriod(
            event_date=date.fromisoformat(values["event_date"]) if values["event_date"] else None,
            start_time=(
                time.fromisoformat(values["event_start_time"])
                if values["event_start_time"]
                else None
            ),
            end_time=(
                time.fromisoformat(values["event_end_time"]) if values["event_end_time"] else None
            ),
            timezone=values["event_timezone"] or None,
        )
    return OperatorGenerationRequest(
        workbook_reference=workbook_reference,
        store=values["store"],
        assignment_date=date.fromisoformat(values["assignment_date"]),
        responsible_auditor=values["responsible_auditor"],
        prepared_by=values["prepared_by"],
        reporting_readiness_declared=readiness_declared,
        requested_variant=values["requested_variant"],
        client=values["client"] or None,
        event_period=event_period,
        reason=values["reason"] or None,
        declared_scope=values["declared_scope"] or None,
        task_reference=values["task_reference"] or None,
        executive_summary=values.get("executive_summary") or None,
        visual_evidence=values.get("visual_evidence") or None,
    )


def _is_explicit_confirmation(value: str | None) -> bool:
    return value == _EXPLICIT_CONFIRMATION_VALUE


def _require_explicit_confirmation(value: str | None) -> bool:
    if not _is_explicit_confirmation(value):
        raise ValueError("an explicit confirmation is required")
    return True


def _stage_workbook(
    upload: UploadFile, *, staging_root: Path, max_upload_bytes: int
) -> tuple[Path, Callable[[], None]]:
    staging_root.mkdir(parents=True, exist_ok=True)
    resolved_root = staging_root.resolve(strict=True)
    directory = Path(tempfile.mkdtemp(prefix="operator-upload-", dir=resolved_root))
    resolved_directory = directory.resolve(strict=True)
    if resolved_directory.parent != resolved_root:
        raise ValueError("No se pudo preparar el workbook de forma segura.")
    target = resolved_directory / "workbook.xlsx"
    total = 0
    try:
        with target.open("xb") as destination:
            while chunk := upload.file.read(64 * 1024):
                total += len(chunk)
                if total > max_upload_bytes:
                    raise _UploadTooLargeError
                destination.write(chunk)
        if total == 0:
            raise ValueError("El workbook recibido está vacío o incompleto.")
    except Exception:
        shutil.rmtree(resolved_directory)
        raise

    def cleanup() -> None:
        if resolved_directory.parent == resolved_root:
            shutil.rmtree(resolved_directory, ignore_errors=True)

    return target, cleanup


def _new_audit_response(
    request: Request,
    *,
    active: GenerationSnapshot | None,
    values: dict[str, str],
    errors: dict[str, str],
    status_code: int = 200,
) -> Response:
    return _TEMPLATES.TemplateResponse(
        request=request,
        name="new_audit.html",
        context={
            "active": active,
            "values": values,
            "errors": errors,
            "first_error": next(iter(errors), None),
            "error_targets": {
                "workbook": "workbook",
                "store": "store",
                "assignment_date": "assignment-date",
                "assignment_date_confirmed": "assignment-date-confirmed",
                "responsible_auditor": "responsible-auditor",
                "prepared_by": "prepared-by",
                "requested_variant": "requested-variant",
                "reporting_readiness_declared": "reporting-readiness",
            },
        },
        status_code=status_code,
    )


def _artifact_response(
    request: Request,
    operations: ReportingOperations,
    execution_id: str,
    *,
    disposition: str,
) -> Response:
    try:
        artifact = operations.read_available_artifact(execution_id)
    except ExecutionNotFoundError:
        return _error_response(
            request,
            status_code=404,
            title="Ejecución no encontrada",
            message="No existe una ejecución disponible con ese identificador.",
        )
    except ArtifactNotAvailableError:
        return _error_response(
            request,
            status_code=409,
            title="Reporte no disponible",
            message="El reporte registrado no está disponible e íntegro actualmente.",
        )
    except (
        ReportingExecutionError,
        ReportingProcessingError,
        ReportingPublicationError,
        ReportingOperationsError,
    ):
        return _error_response(
            request,
            status_code=409,
            title="La ejecución histórica ya no está íntegra",
            message=(
                "La ejecución existe, pero uno o más elementos necesarios no están "
                "disponibles o no son íntegros."
            ),
        )
    return Response(
        content=artifact.content,
        media_type=artifact.media_type,
        headers={"Content-Disposition": f'{disposition}; filename="{artifact.download_name}"'},
    )


def _error_response(
    request: Request,
    *,
    status_code: int,
    title: str,
    message: str,
) -> Response:
    return _TEMPLATES.TemplateResponse(
        request=request,
        name="error.html",
        context={"title": title, "message": message},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _invalid_execution_token_response(request: Request) -> Response:
    return _error_response(
        request,
        status_code=404,
        title="Ejecución no encontrada",
        message="No existe una ejecución disponible con ese identificador.",
    )


def _decode_execution_token(request: Request, execution_token: str) -> str | Response:
    try:
        return ExecutionIdWebToken(execution_token).to_execution_id()
    except InvalidExecutionIdWebToken:
        return _invalid_execution_token_response(request)


def _retry_parent_detail(
    request: Request,
    operations: ReportingOperations,
    execution_id: str,
) -> OperationalExecutionDetail | Response:
    try:
        return operations.get_execution_detail(execution_id)
    except ExecutionNotFoundError:
        return _invalid_execution_token_response(request)
    except (
        ReportingExecutionError,
        ReportingProcessingError,
        ReportingPublicationError,
        ReportingOperationsError,
    ):
        return _error_response(
            request,
            status_code=409,
            title="La ejecución histórica ya no está íntegra",
            message=(
                "La ejecución existe, pero no puede evaluarse de forma segura para reprocesamiento."
            ),
        )


def _retry_not_allowed_response(
    request: Request,
    eligibility: OperationalRetryEligibility,
) -> Response:
    return _error_response(
        request,
        status_code=409,
        title="Esta ejecución no puede reprocesarse",
        message=eligibility.safe_reason or "El core no autorizó el reprocesamiento.",
    )


def _retry_confirmation_response(
    request: Request,
    *,
    detail: OperationalExecutionDetail,
    execution_token: str,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    return _TEMPLATES.TemplateResponse(
        request=request,
        name="retry_confirmation.html",
        context={
            "detail": detail,
            "execution_token": execution_token,
            "error": error,
        },
        status_code=status_code,
    )


def _execution_history_query(
    *,
    store: str | None,
    outcome: str | None,
    variant: str | None,
    page: str,
    limit: str,
) -> ExecutionHistoryQuery:
    try:
        page_number = int(page)
        page_limit = int(limit)
    except (TypeError, ValueError) as error:
        raise InvalidHistoryQueryError("History pagination must use integers.") from error
    try:
        outcome_filter = HistoricalOutcomeFilter(outcome) if outcome else None
    except ValueError as error:
        raise InvalidHistoryQueryError("History outcome filter is not supported.") from error
    query = ExecutionHistoryQuery(
        page=page_number,
        limit=page_limit,
        store_query=store,
        outcome=outcome_filter,
        requested_variant=variant or None,
    )
    return query


def _execution_history_url(query: ExecutionHistoryQuery, page: int) -> str:
    parameters: dict[str, str | int] = {"page": page, "limit": query.limit}
    if query.store_query and query.store_query.strip():
        parameters["store"] = query.store_query.strip()
    if query.outcome is not None:
        parameters["outcome"] = query.outcome.value
    if query.requested_variant is not None:
        parameters["variant"] = query.requested_variant
    return f"/history?{urlencode(parameters)}"


def _history_outcome_label(entry: ExecutionHistoryEntry) -> str:
    if entry.outcome is None:
        return "Sin desenlace final registrado"
    if entry.outcome.value == "success":
        return "Generación completada"
    return "Error de procesamiento capturado"


def _variant_label(variant: str | None) -> str:
    if variant == "executive":
        return "Ejecutivo"
    if variant == "technical":
        return "Técnico"
    return "Tipo de reporte no disponible"


def _outcome_label(detail: OperationalExecutionDetail) -> str:
    if detail.outcome is None:
        return "Sin desenlace final registrado"
    if detail.outcome.value == "success":
        return "Generación completada"
    return "No se pudo generar el reporte"


def _artifact_label(state: ArtifactCurrentState | None) -> str | None:
    if state is ArtifactCurrentState.AVAILABLE:
        return "Reporte disponible"
    if state is ArtifactCurrentState.UNAVAILABLE:
        return "Reporte no disponible"
    if state is ArtifactCurrentState.NOT_INTEGRAL:
        return "Reporte no íntegro"
    return None


def _failure_title(detail: OperationalExecutionDetail) -> str | None:
    if detail.failure is None:
        return None
    if _is_operator_input_failure(detail):
        return "No se pudo procesar el workbook"
    if detail.failure.category in _TECHNICAL_FAILURE_CATEGORIES:
        return "Falló la generación del reporte"
    return "No fue posible completar la operación."


def _is_operator_input_failure(detail: OperationalExecutionDetail) -> bool:
    if detail.failure is None:
        return False
    return detail.failure.category in _INPUT_FAILURE_CATEGORIES or (
        detail.request_context is not None
        and detail.failure.category in {"EXTRACTION_FAILURE", "RESULT_CONSTRUCTION_FAILURE"}
    )
