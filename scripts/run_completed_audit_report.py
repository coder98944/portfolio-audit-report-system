"""Operate the durable completed-audit reporting pipeline."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from audit_system.reporting_execution import (  # noqa: E402
    ExecutionOutcome,
    ReportingExecutionError,
    ReportingExecutionSummary,
)
from audit_system.reporting_operations import (  # noqa: E402
    OperationalExecutionView,
    ReportingOperations,
    ReportingOperationsError,
)
from audit_system.reporting_processing import ReportingProcessingError  # noqa: E402
from audit_system.reporting_publication import ReportingPublicationError  # noqa: E402

EXIT_SUCCESS = 0
EXIT_INTERNAL_ERROR = 1
EXIT_USAGE = 2
EXIT_CAPTURED_FAILURE = 3
EXIT_HISTORY_ERROR = 4


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    _validate_mode(parser, args)
    try:
        operations = ReportingOperations(storage_root=args.output_root)
        if args.list_executions:
            _print_list(operations.list_executions())
            return EXIT_SUCCESS
        if args.reopen_execution is not None:
            _print_execution(operations.reopen(args.reopen_execution))
            return EXIT_SUCCESS
        if args.retry_execution is not None:
            view = operations.retry(args.retry_execution)
            _print_execution(view)
            return _exit_for_execution(view)
        view = operations.generate(
            workbook_reference=args.workbook,
            metadata_reference=args.metadata,
            requested_variant=args.template or "technical",
        )
        _print_execution(view)
        return _exit_for_execution(view)
    except (ReportingExecutionError, ReportingProcessingError, ReportingPublicationError):
        print("error=No fue posible leer una ejecución durable coherente.", file=sys.stderr)
        return EXIT_HISTORY_ERROR
    except ReportingOperationsError:
        print(
            "error=La operación solicitada no está permitida por la historia durable.",
            file=sys.stderr,
        )
        return EXIT_HISTORY_ERROR
    except Exception:
        print("error=No fue posible completar la operación.", file=sys.stderr)
        return EXIT_INTERNAL_ERROR


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", nargs="?", type=Path, help="Workbook terminado a procesar.")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path("artifacts/completed-audit"),
        help="Raíz única del almacenamiento durable local V1–V4.",
    )
    parser.add_argument(
        "--template",
        choices=("technical", "executive"),
        default=None,
        help="Variante HTML requerida.",
    )
    parser.add_argument(
        "--metadata",
        type=Path,
        help="Fuente JSON UTF-8 opcional de metadata.",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--reopen", dest="reopen_execution", metavar="EXECUTION_ID")
    modes.add_argument("--list", dest="list_executions", action="store_true")
    modes.add_argument("--retry", dest="retry_execution", metavar="EXECUTION_ID")
    return parser


def _validate_mode(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    operational_mode = (
        args.reopen_execution is not None
        or args.list_executions
        or args.retry_execution is not None
    )
    if operational_mode and args.workbook is not None:
        parser.error("Los modos reopen, list y retry no aceptan un workbook.")
    if not operational_mode and args.workbook is None:
        parser.error("Debe indicar un workbook o un modo operacional.")
    if operational_mode and args.metadata is not None:
        parser.error("La metadata solo se acepta al generar una ejecución nueva.")
    if operational_mode and args.template is not None:
        parser.error("La variante solo se acepta al generar una ejecución nueva.")


def _exit_for_execution(view: OperationalExecutionView) -> int:
    if view.execution.outcome is ExecutionOutcome.SUCCESS:
        return EXIT_SUCCESS
    if view.execution.outcome is ExecutionOutcome.CAPTURED_FAILURE:
        return EXIT_CAPTURED_FAILURE
    return EXIT_INTERNAL_ERROR


def _print_execution(view: OperationalExecutionView) -> None:
    execution = view.execution
    print(f"execution_id={execution.execution_id}")
    print(f"outcome={execution.outcome.value if execution.outcome is not None else 'none'}")
    print(f"requested_variant={execution.requested_variant}")
    print("checkpoints=" + ",".join(item.stage for item in execution.checkpoints))
    print(f"retry_of={execution.retry_of_execution_id or 'none'}")
    print(f"artifact_history={'registered' if view.artifact_registered else 'not_registered'}")
    print(f"artifact_status={view.artifact_state.value if view.artifact_state else 'none'}")
    if view.artifact_reference is not None:
        print(f"artifact_reference={view.artifact_reference}")
    if execution.failure is not None:
        print(f"failure_category={execution.failure.category}")
        print(f"failure_stage={execution.failure.stage}")
        print(f"failure_message={execution.failure.safe_message}")


def _print_list(executions: tuple[ReportingExecutionSummary, ...]) -> None:
    print(f"executions={len(executions)}")
    for execution in executions:
        values = (
            f"execution_id={execution.execution_id}",
            f"created_at={execution.created_at.isoformat()}",
            f"technical_origin={execution.technical_origin or 'not_listed'}",
            f"requested_variant={execution.requested_variant or 'not_listed'}",
            f"retry_of={execution.retry_of_execution_id or 'none'}",
            f"has_attempted_stage={str(execution.has_attempted_stage).lower()}",
            f"checkpoint_count={execution.completed_checkpoint_count}",
            f"outcome={execution.outcome_label}",
        )
        print("\t".join(values))


if __name__ == "__main__":
    raise SystemExit(main())
