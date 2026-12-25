"""Provisional tracer seam; this module is not a stable validation interface."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ProvisionalConfigurationSnapshot:
    """Version identifiers injected into this tracer, without domain validation."""

    input_contract_version: str
    validation_catalog_version: str
    processor_version: str


@dataclass(frozen=True, slots=True)
class ArchivedExecution:
    """Infrastructure record needed to reopen one tracer execution."""

    execution_id: str
    initiated_by: str
    started_at: datetime
    finished_at: datetime | None
    status: str
    input_name: str
    input_reference: str
    input_sha256: str
    configuration: ProvisionalConfigurationSnapshot
    package_reference: str | None


@dataclass(frozen=True, slots=True)
class ArchivedPackage:
    """Opaque processor output associated with one execution."""

    execution_id: str
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class TracerProcessorResult:
    """Provisional processor output with explicit tracer-only accounting."""

    accounted_validation_ids: frozenset[str]
    payload: Mapping[str, object]


class ValidationRoundTrip:
    """Provisional tracer that preserves, processes, archives, and reopens one input."""

    def __init__(
        self,
        *,
        archive_root: Path,
        configuration_snapshot: ProvisionalConfigurationSnapshot,
        expected_validation_ids: frozenset[str],
        processor: Callable[[Path], TracerProcessorResult],
        execution_id_factory: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._archive_root = archive_root
        self._configuration = configuration_snapshot
        self._expected_validation_ids = expected_validation_ids
        self._processor = processor
        self._execution_id_factory = execution_id_factory or (lambda: str(uuid.uuid4()))
        self._clock = clock or (lambda: datetime.now(UTC))

    def run(self, workbook_path: Path, *, initiated_by: str) -> ArchivedExecution:
        execution_id = self._execution_id_factory()
        preserved_input = self._preserve_input(execution_id, workbook_path)
        input_reference = preserved_input.relative_to(self._archive_root).as_posix()
        package_reference = (Path("packages") / f"{execution_id}.json").as_posix()

        execution = ArchivedExecution(
            execution_id=execution_id,
            initiated_by=initiated_by,
            started_at=self._clock(),
            finished_at=None,
            status="EN_EJECUCIÓN",
            input_name=workbook_path.name,
            input_reference=input_reference,
            input_sha256=_sha256(preserved_input),
            configuration=self._configuration,
            package_reference=None,
        )
        self._write_execution(execution)

        processor_result = self._processor(preserved_input)
        if processor_result.accounted_validation_ids != self._expected_validation_ids:
            raise ValueError("Tracer processor did not account for every expected validation")

        package = ArchivedPackage(
            execution_id=execution_id,
            payload=dict(processor_result.payload),
        )
        self._write_json(self._archive_root / package_reference, asdict(package))

        completed = replace(
            execution,
            finished_at=self._clock(),
            status="COMPLETADA",
            package_reference=package_reference,
        )
        self._write_execution(completed)
        return completed

    def get_execution(self, execution_id: str) -> ArchivedExecution:
        document = self._read_json(self._execution_path(execution_id))
        configuration = ProvisionalConfigurationSnapshot(**document.pop("configuration"))
        started_at = datetime.fromisoformat(document.pop("started_at"))
        finished_at_value = document.pop("finished_at")
        finished_at = (
            datetime.fromisoformat(finished_at_value) if finished_at_value is not None else None
        )
        return ArchivedExecution(
            **document,
            configuration=configuration,
            started_at=started_at,
            finished_at=finished_at,
        )

    def get_package(self, execution_id: str) -> ArchivedPackage:
        execution = self.get_execution(execution_id)
        if execution.package_reference is None:
            raise LookupError(f"Execution {execution_id!r} has no completed package")
        document = self._read_json(self._archive_root / execution.package_reference)
        return ArchivedPackage(**document)

    def list_executions(self) -> list[ArchivedExecution]:
        executions_directory = self._archive_root / "executions"
        if not executions_directory.exists():
            return []
        return [
            self.get_execution(path.stem) for path in sorted(executions_directory.glob("*.json"))
        ]

    def _preserve_input(self, execution_id: str, workbook_path: Path) -> Path:
        target_directory = self._archive_root / "inputs" / execution_id
        target_directory.mkdir(parents=True, exist_ok=False)
        preserved_input = target_directory / workbook_path.name
        shutil.copyfile(workbook_path, preserved_input)
        return preserved_input

    def _write_execution(self, execution: ArchivedExecution) -> None:
        document = asdict(execution)
        document["started_at"] = execution.started_at.isoformat()
        document["finished_at"] = (
            execution.finished_at.isoformat() if execution.finished_at is not None else None
        )
        self._write_json(self._execution_path(execution.execution_id), document)

    def _execution_path(self, execution_id: str) -> Path:
        return self._archive_root / "executions" / f"{execution_id}.json"

    @staticmethod
    def _write_json(path: Path, document: Mapping[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    @staticmethod
    def _read_json(path: Path) -> dict[str, object]:
        return json.loads(path.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
