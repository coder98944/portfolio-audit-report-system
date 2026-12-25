"""Durable execution history for the provisional reporting pipeline."""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as BinasciiError
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from enum import StrEnum
from pathlib import Path

REPORTING_EXECUTION_CONTRACT_ID = "audit-report.reporting-execution.record/1"
NO_FINAL_OUTCOME_RECORDED = "sin desenlace final registrado"

_SAFE_PUBLIC_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}\Z")
_LISTED_TECHNICAL_ORIGINS = frozenset({"CLI"})
_LISTED_REQUESTED_VARIANTS = frozenset({"technical", "executive"})
_UNSAFE_DIAGNOSTIC = re.compile(
    r"traceback|stack\s+trace|exception\s+in\s+thread|"
    r"\bcaused\s+by:|\bfile\s+['\"].+['\"],\s+line\s+\d+|"
    r"\b[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\s*:|"
    r"(?:^|\s)at\s+[A-Za-z_][A-Za-z0-9_.]*\([^)]*\)|"
    r"[A-Za-z]:[\\/]|\\\\[^\\\s]+\\|"
    r"(?:^|\s)/(?:home|users|var|tmp|etc|root|opt|srv|mnt|data)/|"
    r"\b(?:api[_-]?key|access[_-]?token|token|client[_-]?secret|password|passwd|secret)"
    r"\b\s*[:=]|"
    r"\bauthorization\s*:|\bbearer\s+[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)


class ReportingExecutionError(Exception):
    """Base error for durable reporting execution records."""


class ExecutionNotFoundError(ReportingExecutionError):
    """Raised when an execution does not exist in this registry."""


class ExecutionAlreadyExistsError(ReportingExecutionError):
    """Raised when creating an execution would overwrite an existing record."""


class CorruptExecutionRecordError(ReportingExecutionError):
    """Raised when a persisted execution record cannot be interpreted."""


class InvalidHistoryQueryError(ReportingExecutionError):
    """Raised when an operator-history query is outside its closed contract."""


class MissingExecutionContractError(CorruptExecutionRecordError):
    """Raised when a record does not identify its durable contract."""


class UnsupportedExecutionContractError(ReportingExecutionError):
    """Raised when a record uses an unsupported durable contract."""


class InvalidExecutionTransitionError(ReportingExecutionError):
    """Raised when a lifecycle update contradicts the durable history."""


class InvalidExecutionRequestError(ReportingExecutionError):
    """Raised when an interpretable request omits a required execution value."""


class ConcurrentExecutionUpdateError(ReportingExecutionError):
    """Raised when a mutation is based on an obsolete durable revision."""


class LocalExecutionExclusionError(ReportingExecutionError):
    """Raised when local exclusion cannot be acquired without inferring activity."""


class ExecutionOutcome(StrEnum):
    SUCCESS = "success"
    CAPTURED_FAILURE = "captured_failure"


class HistoricalOutcomeFilter(StrEnum):
    """Closed filters over literal historical outcomes, including their absence."""

    SUCCESS = "success"
    CAPTURED_FAILURE = "captured_failure"
    WITHOUT_OUTCOME = "without_outcome"


@dataclass(frozen=True, slots=True)
class SuppliedIdentity:
    """Opaque real identity supplied by a caller; this module does not interpret it."""

    name: str
    value: str


@dataclass(frozen=True, slots=True)
class StageAttempt:
    stage: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class ExecutionCheckpoint:
    stage: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class CapturedFailure:
    stage: str
    occurred_at: datetime
    category: str
    safe_message: str
    controlled_diagnostic: str


@dataclass(frozen=True, slots=True)
class OperatorRequestFacts:
    """Declared facts from the request that originated an operator execution."""

    store: str
    assignment_date: date
    responsible_auditor: str
    prepared_by: str
    product_service: str
    client: str | None
    event_date: date | None
    event_start_time: time | None
    event_end_time: time | None
    event_timezone: str | None
    reason: str | None
    declared_scope: str | None
    task_reference: str | None
    reporting_readiness_declared: bool
    executive_summary: str | None = None
    visual_evidence: str | None = None


@dataclass(frozen=True, slots=True)
class ReportingExecution:
    execution_contract_identity: str
    execution_id: str
    revision: int
    created_at: datetime
    technical_origin: str
    declared_initiator: str | None
    requested_variant: str
    supplied_identities: tuple[SuppliedIdentity, ...]
    retry_of_execution_id: str | None
    last_attempted_stage: StageAttempt | None
    checkpoints: tuple[ExecutionCheckpoint, ...]
    outcome: ExecutionOutcome | None
    outcome_recorded_at: datetime | None
    failure: CapturedFailure | None
    operator_request: OperatorRequestFacts | None = None

    @property
    def outcome_label(self) -> str:
        if self.outcome is ExecutionOutcome.SUCCESS:
            return "éxito"
        if self.outcome is ExecutionOutcome.CAPTURED_FAILURE:
            return "fallo capturado"
        return NO_FINAL_OUTCOME_RECORDED


@dataclass(frozen=True, slots=True)
class ReportingExecutionSummary:
    """Safe general-history projection without caller-supplied identity details."""

    execution_id: str
    created_at: datetime
    technical_origin: str | None
    requested_variant: str | None
    retry_of_execution_id: str | None
    has_attempted_stage: bool
    completed_checkpoint_count: int
    outcome_label: str


@dataclass(frozen=True, slots=True)
class ExecutionHistoryEntry:
    """Exact V1 allowlist for one verified operator-history row."""

    execution_id: str
    store: str | None
    assignment_date: date | None
    created_at: datetime
    requested_variant: str | None
    outcome: ExecutionOutcome | None
    retry_of_execution_id: str | None


@dataclass(frozen=True, slots=True)
class UnavailableExecutionHistoryEntry:
    """Localized unreadable V1 record with only a safe reference when recoverable."""

    execution_id: str | None


@dataclass(frozen=True, slots=True)
class ExecutionHistoryQuery:
    """Bounded deterministic query over V1 execution history."""

    page: int = 1
    limit: int = 20
    store_query: str | None = None
    outcome: HistoricalOutcomeFilter | None = None
    requested_variant: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionHistoryPage:
    """One bounded page from the V1-owned operator history projection."""

    items: tuple[ExecutionHistoryEntry, ...]
    corrupt_entries: tuple[UnavailableExecutionHistoryEntry, ...]
    page: int
    limit: int
    total_items: int
    total_pages: int
    has_previous: bool
    has_next: bool


class ReportingExecutionRegistry:
    """Create and reopen durable local reporting execution records."""

    def __init__(
        self,
        *,
        archive_root: Path,
        execution_id_factory: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._archive_root = archive_root
        self._execution_id_factory = execution_id_factory or (lambda: str(uuid.uuid4()))
        self._clock = clock or (lambda: datetime.now(UTC))

    def create_execution(
        self,
        *,
        technical_origin: str,
        requested_variant: str,
        declared_initiator: str | None = None,
        supplied_identities: Mapping[str, str] | None = None,
        retry_of_execution_id: str | None = None,
        operator_request: OperatorRequestFacts | None = None,
    ) -> ReportingExecution:
        _require_public_identifier("technical_origin", technical_origin)
        _require_public_identifier("requested_variant", requested_variant)
        if declared_initiator is not None:
            _require_non_blank("declared_initiator", declared_initiator)
        for name, value in (supplied_identities or {}).items():
            _require_non_blank("supplied identity name", name)
            _require_non_blank("supplied identity value", value)
        if operator_request is not None:
            _validate_operator_request_facts(operator_request)
        parent_lock = (
            self._execution_lock(retry_of_execution_id)
            if retry_of_execution_id is not None
            else nullcontext()
        )
        with parent_lock:
            if retry_of_execution_id is not None:
                self.get_execution(retry_of_execution_id)
            execution_id = self._execution_id_factory()
            _require_non_blank("execution_id", execution_id)
            execution = ReportingExecution(
                execution_contract_identity=REPORTING_EXECUTION_CONTRACT_ID,
                execution_id=execution_id,
                revision=0,
                created_at=self._now(),
                technical_origin=technical_origin,
                declared_initiator=declared_initiator,
                requested_variant=requested_variant,
                supplied_identities=tuple(
                    SuppliedIdentity(name, value)
                    for name, value in sorted((supplied_identities or {}).items())
                ),
                retry_of_execution_id=retry_of_execution_id,
                last_attempted_stage=None,
                checkpoints=(),
                outcome=None,
                outcome_recorded_at=None,
                failure=None,
                operator_request=operator_request,
            )
            self._write_new_execution(execution)
            return execution

    def record_stage_attempt(
        self,
        execution_id: str,
        stage: str,
        *,
        expected_revision: int | None = None,
    ) -> ReportingExecution:
        _require_public_identifier("stage", stage)
        with self._execution_lock(execution_id):
            execution = self._load_for_mutation(execution_id, expected_revision)
            updated = replace(
                execution,
                revision=execution.revision + 1,
                last_attempted_stage=StageAttempt(stage=stage, recorded_at=self._now()),
            )
            self._write_existing_execution(updated)
            return updated

    def record_supplied_identity(
        self,
        execution_id: str,
        name: str,
        value: str,
        *,
        expected_revision: int | None = None,
    ) -> ReportingExecution:
        """Add one real component identity through the V1 authority."""

        _require_non_blank("supplied identity name", name)
        _require_non_blank("supplied identity value", value)
        with self._execution_lock(execution_id):
            execution = self._load_for_mutation(execution_id, expected_revision)
            if any(identity.name == name for identity in execution.supplied_identities):
                raise InvalidExecutionTransitionError(
                    "A supplied component identity cannot be replaced."
                )
            updated = replace(
                execution,
                revision=execution.revision + 1,
                supplied_identities=tuple(
                    sorted(
                        (*execution.supplied_identities, SuppliedIdentity(name, value)),
                        key=lambda identity: identity.name,
                    )
                ),
            )
            self._write_existing_execution(updated)
            return updated

    def record_checkpoint(
        self,
        execution_id: str,
        stage: str,
        *,
        expected_revision: int | None = None,
    ) -> ReportingExecution:
        _require_public_identifier("stage", stage)
        with self._execution_lock(execution_id):
            execution = self._load_for_mutation(execution_id, expected_revision)
            if (
                execution.last_attempted_stage is None
                or execution.last_attempted_stage.stage != stage
            ):
                raise InvalidExecutionTransitionError(
                    "A checkpoint must match the last attempted stage."
                )
            updated = replace(
                execution,
                revision=execution.revision + 1,
                checkpoints=(
                    *execution.checkpoints,
                    ExecutionCheckpoint(stage=stage, recorded_at=self._now()),
                ),
            )
            self._write_existing_execution(updated)
            return updated

    def record_success(
        self, execution_id: str, *, expected_revision: int | None = None
    ) -> ReportingExecution:
        with self._execution_lock(execution_id):
            execution = self._load_for_mutation(execution_id, expected_revision)
            updated = replace(
                execution,
                revision=execution.revision + 1,
                outcome=ExecutionOutcome.SUCCESS,
                outcome_recorded_at=self._now(),
            )
            self._write_existing_execution(updated)
            return updated

    def record_failure(
        self,
        execution_id: str,
        *,
        stage: str,
        category: str,
        safe_message: str,
        controlled_diagnostic: str,
        expected_revision: int | None = None,
    ) -> ReportingExecution:
        _require_public_identifier("stage", stage)
        _require_public_identifier("category", category)
        _require_controlled_text("safe_message", safe_message)
        _require_controlled_text("controlled_diagnostic", controlled_diagnostic)
        with self._execution_lock(execution_id):
            execution = self._load_for_mutation(execution_id, expected_revision)
            occurred_at = self._now()
            updated = replace(
                execution,
                revision=execution.revision + 1,
                outcome=ExecutionOutcome.CAPTURED_FAILURE,
                outcome_recorded_at=occurred_at,
                failure=CapturedFailure(
                    stage=stage,
                    occurred_at=occurred_at,
                    category=category,
                    safe_message=safe_message,
                    controlled_diagnostic=controlled_diagnostic,
                ),
            )
            self._write_existing_execution(updated)
            return updated

    def get_execution(self, execution_id: str) -> ReportingExecution:
        _require_non_blank("execution_id", execution_id)
        path = self._execution_path(execution_id)
        return self._read_execution(path, expected_execution_id=execution_id)

    def _read_execution(
        self, path: Path, *, expected_execution_id: str | None = None
    ) -> ReportingExecution:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise ExecutionNotFoundError(
                f"Execution {expected_execution_id!r} does not exist."
            ) from error
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CorruptExecutionRecordError(
                f"Execution record {expected_execution_id or path.name!r} cannot be read."
            ) from error
        if not isinstance(document, dict):
            raise CorruptExecutionRecordError(
                f"Execution record {expected_execution_id or path.name!r} must contain an object."
            )
        contract_identity = document.get("execution_contract_identity")
        if contract_identity is None:
            raise MissingExecutionContractError(
                f"Execution record {expected_execution_id or path.name!r} has no contract identity."
            )
        if contract_identity != REPORTING_EXECUTION_CONTRACT_ID:
            raise UnsupportedExecutionContractError(
                "Execution record "
                f"{expected_execution_id or path.name!r} uses an unsupported contract."
            )
        try:
            execution = _execution_from_document(document)
        except (KeyError, TypeError, ValueError) as error:
            raise CorruptExecutionRecordError(
                f"Execution record {expected_execution_id or path.name!r} has invalid content."
            ) from error
        if expected_execution_id is not None and execution.execution_id != expected_execution_id:
            raise CorruptExecutionRecordError(
                f"Execution record {expected_execution_id!r} identity does not match its reference."
            )
        if expected_execution_id is None and path != self._execution_path(execution.execution_id):
            raise CorruptExecutionRecordError(
                f"Execution record {path.name!r} identity does not match its reference."
            )
        return execution

    def list_executions(self) -> tuple[ReportingExecutionSummary, ...]:
        executions_directory = self._archive_root / "executions"
        if not executions_directory.exists():
            return ()
        executions = (self._read_execution(path) for path in executions_directory.glob("*.json"))
        return tuple(
            _execution_summary(execution)
            for execution in sorted(
                executions,
                key=lambda item: (item.created_at, item.execution_id),
            )
        )

    def query_execution_history(self, query: ExecutionHistoryQuery) -> ExecutionHistoryPage:
        """Return a bounded safe page while localizing unreadable V1 records."""

        normalized_store = _validate_history_query(query)
        executions_directory = self._archive_root / "executions"
        verified: list[ExecutionHistoryEntry] = []
        unavailable: list[UnavailableExecutionHistoryEntry] = []
        if executions_directory.exists():
            for path in sorted(executions_directory.glob("*.json"), key=lambda item: item.name):
                try:
                    execution = self._read_execution(path)
                except ReportingExecutionError:
                    unavailable.append(
                        UnavailableExecutionHistoryEntry(
                            execution_id=_safe_execution_reference_from_path(path)
                        )
                    )
                    continue
                entry = _execution_history_entry(execution)
                if _matches_history_query(entry, query, normalized_store):
                    verified.append(entry)
        verified.sort(key=lambda item: (item.created_at, item.execution_id), reverse=True)
        total_items = len(verified)
        total_pages = (total_items + query.limit - 1) // query.limit
        start = (query.page - 1) * query.limit
        page_items = tuple(verified[start : start + query.limit])
        return ExecutionHistoryPage(
            items=page_items,
            corrupt_entries=tuple(unavailable),
            page=query.page,
            limit=query.limit,
            total_items=total_items,
            total_pages=total_pages,
            has_previous=query.page > 1 and total_items > 0,
            has_next=query.page < total_pages,
        )

    def get_retry_parent(self, execution_id: str) -> ReportingExecution | None:
        execution = self.get_execution(execution_id)
        if execution.retry_of_execution_id is None:
            return None
        return self.get_execution(execution.retry_of_execution_id)

    def list_direct_retries(self, execution_id: str) -> tuple[ReportingExecutionSummary, ...]:
        self.get_execution(execution_id)
        return tuple(
            execution
            for execution in self.list_executions()
            if execution.retry_of_execution_id == execution_id
        )

    def _write_new_execution(self, execution: ReportingExecution) -> None:
        path = self._execution_path(execution.execution_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        document = _execution_to_document(execution)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as record:
                json.dump(document, record, ensure_ascii=False, indent=2, sort_keys=True)
                record.write("\n")
                record.flush()
                os.fsync(record.fileno())
            os.link(temporary_path, path)
            _sync_directory(path.parent)
        except FileExistsError as error:
            raise ExecutionAlreadyExistsError(
                f"Execution {execution.execution_id!r} already exists."
            ) from error
        finally:
            temporary_path.unlink(missing_ok=True)

    def _write_existing_execution(self, execution: ReportingExecution) -> None:
        path = self._execution_path(execution.execution_id)
        document = _execution_to_document(execution)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as record:
                json.dump(document, record, ensure_ascii=False, indent=2, sort_keys=True)
                record.write("\n")
                record.flush()
                os.fsync(record.fileno())
            os.replace(temporary_path, path)
            _sync_directory(path.parent)
        finally:
            temporary_path.unlink(missing_ok=True)

    def _execution_path(self, execution_id: str) -> Path:
        encoded_id = urlsafe_b64encode(execution_id.encode("utf-8")).decode("ascii")
        return self._archive_root / "executions" / f"id-{encoded_id}.json"

    @contextmanager
    def _execution_lock(self, execution_id: str) -> Iterator[None]:
        lock_path = self._execution_path(execution_id).with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            lock_path.mkdir()
        except FileExistsError as error:
            raise LocalExecutionExclusionError(
                f"Local exclusion could not be acquired for execution {execution_id!r}."
            ) from error
        try:
            yield
        finally:
            lock_path.rmdir()

    def _load_for_mutation(
        self, execution_id: str, expected_revision: int | None
    ) -> ReportingExecution:
        execution = self.get_execution(execution_id)
        if expected_revision is not None:
            if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
                raise InvalidExecutionRequestError(
                    "expected_revision must be a non-negative integer."
                )
            if expected_revision < 0:
                raise InvalidExecutionRequestError(
                    "expected_revision must be a non-negative integer."
                )
            if execution.revision != expected_revision:
                raise ConcurrentExecutionUpdateError(
                    f"Execution {execution_id!r} was read from a stale revision."
                )
        self._require_mutable(execution)
        return execution

    def _now(self) -> datetime:
        instant = self._clock()
        if not isinstance(instant, datetime) or instant.utcoffset() is None:
            raise InvalidExecutionRequestError("clock must return a timezone-aware datetime.")
        return instant

    def _require_mutable(self, execution: ReportingExecution) -> None:
        if execution.outcome is not None:
            raise InvalidExecutionTransitionError("A finalized execution cannot be changed.")
        if any(
            candidate.retry_of_execution_id == execution.execution_id
            for candidate in self.list_executions()
        ):
            raise InvalidExecutionTransitionError(
                "An execution used as a retry parent cannot be changed."
            )


def _execution_to_document(execution: ReportingExecution) -> dict[str, object]:
    return {
        "execution_contract_identity": execution.execution_contract_identity,
        "execution_id": execution.execution_id,
        "revision": execution.revision,
        "created_at": execution.created_at.isoformat(),
        "technical_origin": execution.technical_origin,
        "declared_initiator": execution.declared_initiator,
        "requested_variant": execution.requested_variant,
        "supplied_identities": [
            {"name": identity.name, "value": identity.value}
            for identity in execution.supplied_identities
        ],
        "retry_of_execution_id": execution.retry_of_execution_id,
        "last_attempted_stage": _stage_attempt_to_document(execution.last_attempted_stage),
        "checkpoints": [
            {"stage": checkpoint.stage, "recorded_at": checkpoint.recorded_at.isoformat()}
            for checkpoint in execution.checkpoints
        ],
        "outcome": execution.outcome.value if execution.outcome is not None else None,
        "outcome_recorded_at": (
            execution.outcome_recorded_at.isoformat()
            if execution.outcome_recorded_at is not None
            else None
        ),
        "failure": _failure_to_document(execution.failure),
        "operator_request": _operator_request_to_document(execution.operator_request),
    }


def _execution_from_document(document: dict[str, object]) -> ReportingExecution:
    contract_identity = _required_string(document, "execution_contract_identity")
    execution_id = _required_string(document, "execution_id")
    identities = document["supplied_identities"]
    if not isinstance(identities, list):
        raise TypeError("supplied_identities must be a list")
    checkpoints = document["checkpoints"]
    if not isinstance(checkpoints, list):
        raise TypeError("checkpoints must be a list")
    execution = ReportingExecution(
        execution_contract_identity=contract_identity,
        execution_id=execution_id,
        revision=_required_revision(document),
        created_at=_required_datetime(document, "created_at"),
        technical_origin=_required_public_identifier(document, "technical_origin"),
        declared_initiator=_optional_string(document, "declared_initiator"),
        requested_variant=_required_public_identifier(document, "requested_variant"),
        supplied_identities=tuple(
            SuppliedIdentity(
                _required_string(_required_object(identity, "supplied identity"), "name"),
                _required_string(_required_object(identity, "supplied identity"), "value"),
            )
            for identity in identities
        ),
        retry_of_execution_id=_optional_string(document, "retry_of_execution_id"),
        last_attempted_stage=_stage_attempt_from_document(document["last_attempted_stage"]),
        checkpoints=tuple(
            ExecutionCheckpoint(
                stage=_required_public_identifier(
                    _required_object(checkpoint, "checkpoint"), "stage"
                ),
                recorded_at=_required_datetime(
                    _required_object(checkpoint, "checkpoint"), "recorded_at"
                ),
            )
            for checkpoint in checkpoints
        ),
        outcome=(
            None
            if document["outcome"] is None
            else ExecutionOutcome(_required_string(document, "outcome"))
        ),
        outcome_recorded_at=_optional_datetime(document, "outcome_recorded_at"),
        failure=_failure_from_document(document["failure"]),
        operator_request=_operator_request_from_document(document.get("operator_request")),
    )
    _validate_persisted_lifecycle(execution)
    return execution


_OPERATOR_REQUEST_FIELDS = frozenset(
    {
        "store",
        "assignment_date",
        "responsible_auditor",
        "prepared_by",
        "product_service",
        "client",
        "event_date",
        "event_start_time",
        "event_end_time",
        "event_timezone",
        "reason",
        "declared_scope",
        "task_reference",
        "reporting_readiness_declared",
        "executive_summary",
        "visual_evidence",
    }
)


def _operator_request_to_document(facts: OperatorRequestFacts | None) -> dict[str, object] | None:
    if facts is None:
        return None
    return {
        "store": facts.store,
        "assignment_date": facts.assignment_date.isoformat(),
        "responsible_auditor": facts.responsible_auditor,
        "prepared_by": facts.prepared_by,
        "product_service": facts.product_service,
        "client": facts.client,
        "event_date": facts.event_date.isoformat() if facts.event_date is not None else None,
        "event_start_time": (
            facts.event_start_time.isoformat() if facts.event_start_time is not None else None
        ),
        "event_end_time": (
            facts.event_end_time.isoformat() if facts.event_end_time is not None else None
        ),
        "event_timezone": facts.event_timezone,
        "reason": facts.reason,
        "declared_scope": facts.declared_scope,
        "task_reference": facts.task_reference,
        "reporting_readiness_declared": facts.reporting_readiness_declared,
        "executive_summary": facts.executive_summary,
        "visual_evidence": facts.visual_evidence,
    }


def _operator_request_from_document(document: object) -> OperatorRequestFacts | None:
    if document is None:
        return None
    if not isinstance(document, dict):
        raise TypeError("operator_request must be an object")
    doc_keys = set(document)
    valid_key_sets = (
        _OPERATOR_REQUEST_FIELDS,
        _OPERATOR_REQUEST_FIELDS - {"visual_evidence"},
        _OPERATOR_REQUEST_FIELDS - {"executive_summary"},
        _OPERATOR_REQUEST_FIELDS - {"executive_summary", "visual_evidence"},
    )
    if doc_keys not in valid_key_sets:
        raise ValueError("operator_request fields do not match its contract")
    readiness = document["reporting_readiness_declared"]
    if not isinstance(readiness, bool):
        raise TypeError("reporting_readiness_declared must be a boolean")
    facts = OperatorRequestFacts(
        store=_required_string(document, "store"),
        assignment_date=date.fromisoformat(_required_string(document, "assignment_date")),
        responsible_auditor=_required_string(document, "responsible_auditor"),
        prepared_by=_required_string(document, "prepared_by"),
        product_service=_required_string(document, "product_service"),
        client=_optional_string(document, "client"),
        event_date=_optional_date(document, "event_date"),
        event_start_time=_optional_time(document, "event_start_time"),
        event_end_time=_optional_time(document, "event_end_time"),
        event_timezone=_optional_string(document, "event_timezone"),
        reason=_optional_string(document, "reason"),
        declared_scope=_optional_string(document, "declared_scope"),
        task_reference=_optional_string(document, "task_reference"),
        reporting_readiness_declared=readiness,
        executive_summary=(
            _optional_string(document, "executive_summary")
            if "executive_summary" in document
            else None
        ),
        visual_evidence=(
            _optional_string(document, "visual_evidence") if "visual_evidence" in document else None
        ),
    )
    _validate_operator_request_facts(facts)
    return facts


def _validate_operator_request_facts(facts: OperatorRequestFacts) -> None:
    for name, value in (
        ("store", facts.store),
        ("responsible_auditor", facts.responsible_auditor),
        ("prepared_by", facts.prepared_by),
        ("product_service", facts.product_service),
    ):
        _require_non_blank(name, value)
    for name, value in (
        ("client", facts.client),
        ("event_timezone", facts.event_timezone),
        ("reason", facts.reason),
        ("declared_scope", facts.declared_scope),
        ("task_reference", facts.task_reference),
        ("executive_summary", facts.executive_summary),
        ("visual_evidence", facts.visual_evidence),
    ):
        if value is not None:
            _require_non_blank(name, value)
    if not isinstance(facts.assignment_date, date) or isinstance(facts.assignment_date, datetime):
        raise InvalidExecutionRequestError("assignment_date must be a date")
    if facts.event_date is not None and (
        not isinstance(facts.event_date, date) or isinstance(facts.event_date, datetime)
    ):
        raise InvalidExecutionRequestError("event_date must be a date")
    for name, value in (
        ("event_start_time", facts.event_start_time),
        ("event_end_time", facts.event_end_time),
    ):
        if value is not None and not isinstance(value, time):
            raise InvalidExecutionRequestError(f"{name} must be a time")
    if facts.reporting_readiness_declared is not True:
        raise InvalidExecutionRequestError("reporting readiness must be declared")


def _optional_date(document: Mapping[str, object], key: str) -> date | None:
    value = document[key]
    return None if value is None else date.fromisoformat(_required_string(document, key))


def _optional_time(document: Mapping[str, object], key: str) -> time | None:
    value = document[key]
    return None if value is None else time.fromisoformat(_required_string(document, key))


def _stage_attempt_to_document(stage: StageAttempt | None) -> dict[str, str] | None:
    if stage is None:
        return None
    return {"stage": stage.stage, "recorded_at": stage.recorded_at.isoformat()}


def _stage_attempt_from_document(document: object) -> StageAttempt | None:
    if document is None:
        return None
    if not isinstance(document, dict):
        raise TypeError("last_attempted_stage must be an object")
    return StageAttempt(
        stage=_required_public_identifier(document, "stage"),
        recorded_at=_required_datetime(document, "recorded_at"),
    )


def _failure_to_document(failure: CapturedFailure | None) -> dict[str, str] | None:
    if failure is None:
        return None
    return {
        "stage": failure.stage,
        "occurred_at": failure.occurred_at.isoformat(),
        "category": failure.category,
        "safe_message": failure.safe_message,
        "controlled_diagnostic": failure.controlled_diagnostic,
    }


def _failure_from_document(document: object) -> CapturedFailure | None:
    if document is None:
        return None
    if not isinstance(document, dict):
        raise TypeError("failure must be an object")
    return CapturedFailure(
        stage=_required_public_identifier(document, "stage"),
        occurred_at=_required_datetime(document, "occurred_at"),
        category=_required_public_identifier(document, "category"),
        safe_message=_required_controlled_string(document, "safe_message"),
        controlled_diagnostic=_required_controlled_string(document, "controlled_diagnostic"),
    )


def _validate_persisted_lifecycle(execution: ReportingExecution) -> None:
    if execution.outcome is None:
        if execution.outcome_recorded_at is not None or execution.failure is not None:
            raise ValueError("an execution without outcome cannot have outcome evidence")
        return
    if execution.outcome_recorded_at is None:
        raise ValueError("a final outcome requires its recorded time")
    if execution.outcome is ExecutionOutcome.SUCCESS:
        if execution.failure is not None:
            raise ValueError("a successful execution cannot have a captured failure")
        return
    failure = execution.failure
    if failure is None:
        raise ValueError("a captured failure outcome requires failure evidence")
    if failure.occurred_at != execution.outcome_recorded_at:
        raise ValueError("captured failure time must match the outcome time")


def _required_object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    return value


def _required_revision(document: dict[str, object]) -> int:
    value = document["revision"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError("revision must be a non-negative integer")
    return value


def _required_string(document: dict[str, object], field: str) -> str:
    value = document[field]
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"{field} must be a non-blank string")
    return value


def _optional_string(document: dict[str, object], field: str) -> str | None:
    value = document[field]
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"{field} must be null or a non-blank string")
    return value


def _required_controlled_string(document: dict[str, object], field: str) -> str:
    value = _required_string(document, field)
    if _controlled_diagnostic_violation(value) is not None:
        raise ValueError(f"{field} violates the controlled diagnostic policy")
    return value


def _required_public_identifier(document: dict[str, object], field: str) -> str:
    value = _required_string(document, field)
    if _SAFE_PUBLIC_IDENTIFIER.fullmatch(value) is None:
        raise ValueError(f"{field} must be a safe technical identifier")
    return value


def _required_datetime(document: dict[str, object], field: str) -> datetime:
    value = document[field]
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a datetime string")
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone")
    return instant


def _optional_datetime(document: dict[str, object], field: str) -> datetime | None:
    if document[field] is None:
        return None
    return _required_datetime(document, field)


def _validate_history_query(query: ExecutionHistoryQuery) -> str | None:
    if not isinstance(query.page, int) or isinstance(query.page, bool) or query.page < 1:
        raise InvalidHistoryQueryError("History page must be a positive integer.")
    if (
        not isinstance(query.limit, int)
        or isinstance(query.limit, bool)
        or not 1 <= query.limit <= 50
    ):
        raise InvalidHistoryQueryError("History limit must be between 1 and 50.")
    if query.outcome is not None and not isinstance(query.outcome, HistoricalOutcomeFilter):
        raise InvalidHistoryQueryError("History outcome filter is not supported.")
    if query.requested_variant not in {None, "technical", "executive"}:
        raise InvalidHistoryQueryError("History variant filter is not supported.")
    if query.store_query is None:
        return None
    if not isinstance(query.store_query, str):
        raise InvalidHistoryQueryError("History store query must be text.")
    normalized = query.store_query.strip()
    if len(normalized) > 200:
        raise InvalidHistoryQueryError("History store query is too long.")
    return normalized.casefold() or None


def _execution_history_entry(execution: ReportingExecution) -> ExecutionHistoryEntry:
    facts = execution.operator_request
    return ExecutionHistoryEntry(
        execution_id=execution.execution_id,
        store=facts.store if facts is not None else None,
        assignment_date=facts.assignment_date if facts is not None else None,
        created_at=execution.created_at,
        requested_variant=(
            execution.requested_variant
            if execution.requested_variant in _LISTED_REQUESTED_VARIANTS
            else None
        ),
        outcome=execution.outcome,
        retry_of_execution_id=execution.retry_of_execution_id,
    )


def _matches_history_query(
    entry: ExecutionHistoryEntry,
    query: ExecutionHistoryQuery,
    normalized_store: str | None,
) -> bool:
    if normalized_store is not None and (
        entry.store is None or normalized_store not in entry.store.casefold()
    ):
        return False
    if query.requested_variant is not None and entry.requested_variant != query.requested_variant:
        return False
    if query.outcome is HistoricalOutcomeFilter.SUCCESS:
        return entry.outcome is ExecutionOutcome.SUCCESS
    if query.outcome is HistoricalOutcomeFilter.CAPTURED_FAILURE:
        return entry.outcome is ExecutionOutcome.CAPTURED_FAILURE
    if query.outcome is HistoricalOutcomeFilter.WITHOUT_OUTCOME:
        return entry.outcome is None
    return True


def _safe_execution_reference_from_path(path: Path) -> str | None:
    if not path.name.startswith("id-") or path.suffix != ".json":
        return None
    encoded = path.name[3:-5]
    try:
        decoded = b64decode(encoded.encode("ascii"), altchars=b"-_", validate=True).decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError, BinasciiError, ValueError):
        return None
    if urlsafe_b64encode(decoded.encode("utf-8")).decode("ascii") != encoded:
        return None
    if _SAFE_PUBLIC_IDENTIFIER.fullmatch(decoded) is None:
        return None
    return decoded


def _execution_summary(execution: ReportingExecution) -> ReportingExecutionSummary:
    return ReportingExecutionSummary(
        execution_id=execution.execution_id,
        created_at=execution.created_at,
        technical_origin=(
            execution.technical_origin
            if execution.technical_origin in _LISTED_TECHNICAL_ORIGINS
            else None
        ),
        requested_variant=(
            execution.requested_variant
            if execution.requested_variant in _LISTED_REQUESTED_VARIANTS
            else None
        ),
        retry_of_execution_id=execution.retry_of_execution_id,
        has_attempted_stage=execution.last_attempted_stage is not None,
        completed_checkpoint_count=len(execution.checkpoints),
        outcome_label=execution.outcome_label,
    )


def _require_non_blank(label: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise InvalidExecutionRequestError(f"{label} must be a non-blank string.")


def _require_controlled_text(label: str, value: object) -> None:
    _require_non_blank(label, value)
    violation = _controlled_diagnostic_violation(value)
    if violation is not None:
        raise InvalidExecutionRequestError(
            f"{label} must satisfy the controlled diagnostic policy: {violation}."
        )


def _controlled_diagnostic_violation(value: str) -> str | None:
    if "\n" in value or "\r" in value:
        return "multiline content is not allowed"
    if len(value) > 1000:
        return "content exceeds 1000 characters"
    if _UNSAFE_DIAGNOSTIC.search(value) is not None:
        return "an unsafe runtime, path, or secret pattern was detected"
    return None


def _require_public_identifier(label: str, value: object) -> None:
    _require_non_blank(label, value)
    if _SAFE_PUBLIC_IDENTIFIER.fullmatch(value) is None:
        raise InvalidExecutionRequestError(f"{label} must be a safe technical identifier.")


def _sync_directory(directory: Path) -> None:
    """Persist directory-entry changes where the platform exposes that primitive."""
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
