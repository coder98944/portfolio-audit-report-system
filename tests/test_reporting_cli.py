import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from audit_system.reporting_execution import ExecutionOutcome, ReportingExecutionRegistry
from audit_system.reporting_operations import ReportingOperations
from audit_system.reporting_processing import ReportingProcessingPipeline
from audit_system.reporting_publication import ReportingPublicationPipeline
from scripts import run_completed_audit_report as cli
from tests.test_completed_audit_report import _build_completed_audit

SCRIPT = "scripts/run_completed_audit_report.py"


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, SCRIPT, *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def _fields(output: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def test_generate_success_exposes_execution_and_registered_artifact(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx")
    storage = tmp_path / "storage"

    result = _run(str(workbook), "--output-root", str(storage))

    fields = _fields(result.stdout)
    assert result.returncode == 0
    assert fields["execution_id"]
    assert fields["outcome"] == "success"
    assert fields["requested_variant"] == "technical"
    assert fields["artifact_status"] == "available"
    assert (storage / fields["artifact_reference"]).is_file()
    assert "PRIVATE-workbook.xlsx" not in (storage / fields["artifact_reference"]).read_text(
        encoding="utf-8"
    )


def test_interpretable_missing_workbook_creates_captured_failure(tmp_path: Path) -> None:
    missing = tmp_path / "SENSITIVE-missing.xlsx"
    storage = tmp_path / "storage"

    result = _run(str(missing), "--output-root", str(storage))

    fields = _fields(result.stdout)
    assert result.returncode == 3
    assert fields["execution_id"]
    assert fields["outcome"] == "captured_failure"
    assert fields["failure_category"] == "WORKBOOK_NOT_FOUND"
    assert str(missing.resolve()) not in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    assert len(ReportingExecutionRegistry(archive_root=storage).list_executions()) == 1


def test_invalid_cli_syntax_does_not_create_execution(tmp_path: Path) -> None:
    storage = tmp_path / "storage"

    result = _run("--template", "invalid", "--output-root", str(storage))

    assert result.returncode == 2
    assert ReportingExecutionRegistry(archive_root=storage).list_executions() == ()


@pytest.mark.parametrize(
    "arguments",
    [
        ("--reopen", "execution-id", "--template", "technical"),
        ("--reopen", "execution-id", "--template", "executive"),
        ("--list", "--template", "technical"),
        ("--retry", "execution-id", "--template", "technical"),
        ("--reopen", "execution-id", "--metadata", "metadata.json"),
        ("--list", "--metadata", "metadata.json"),
        ("workbook.xlsx", "--reopen", "execution-id"),
        ("workbook.xlsx", "--retry", "execution-id"),
        ("--reopen", "execution-id", "--list"),
        ("--reopen", "execution-id", "--retry", "other-id"),
        ("--list", "--retry", "execution-id"),
    ],
)
def test_generation_options_and_operational_modes_are_mutually_exclusive(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    storage = tmp_path / "storage"

    result = _run(*arguments, "--output-root", str(storage))

    assert result.returncode == 2
    assert ReportingExecutionRegistry(archive_root=storage).list_executions() == ()


def test_reopen_and_list_use_safe_operational_projections(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "PRIVATE-workbook.xlsx")
    metadata = tmp_path / "PRIVATE-metadata.json"
    metadata.write_text('{"cliente": "SECRET CLIENT"}', encoding="utf-8")
    storage = tmp_path / "storage"
    generated = _run(
        str(workbook),
        "--template",
        "executive",
        "--metadata",
        str(metadata),
        "--output-root",
        str(storage),
    )
    execution_id = _fields(generated.stdout)["execution_id"]

    reopened = _run("--reopen", execution_id, "--output-root", str(storage))
    listed = _run("--list", "--output-root", str(storage))

    assert reopened.returncode == 0
    assert _fields(reopened.stdout)["artifact_history"] == "registered"
    assert _fields(reopened.stdout)["artifact_status"] == "available"
    assert listed.returncode == 0
    assert execution_id in listed.stdout
    for sensitive in ("PRIVATE-workbook", "PRIVATE-metadata", "SECRET CLIENT", str(storage)):
        assert sensitive not in reopened.stdout + listed.stdout


def test_retry_creates_a_new_execution_from_preserved_sources(tmp_path: Path) -> None:
    workbook = _build_completed_audit(tmp_path / "workbook.xlsx")
    metadata = tmp_path / "metadata.json"
    metadata.write_text("{invalid", encoding="utf-8")
    storage = tmp_path / "storage"
    parent_result = _run(
        str(workbook),
        "--metadata",
        str(metadata),
        "--output-root",
        str(storage),
    )
    parent_id = _fields(parent_result.stdout)["execution_id"]
    workbook.unlink()
    metadata.unlink()

    child_result = _run("--retry", parent_id, "--output-root", str(storage))

    fields = _fields(child_result.stdout)
    assert child_result.returncode == 3
    assert fields["execution_id"] != parent_id
    assert fields["retry_of"] == parent_id
    child = ReportingExecutionRegistry(archive_root=storage).get_execution(fields["execution_id"])
    assert child.retry_of_execution_id == parent_id
    assert child.requested_variant == "technical"
    assert str(workbook.resolve()) not in child_result.stdout + child_result.stderr
    assert str(metadata.resolve()) not in child_result.stdout + child_result.stderr
    assert str(storage.resolve()) not in child_result.stdout + child_result.stderr


def test_generate_does_not_report_success_when_v1_cannot_record_it(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    storage = tmp_path / "storage"
    processing = ReportingProcessingPipeline(storage_root=storage)
    publication = ReportingPublicationPipeline(storage_root=storage)

    def fail_success(_execution_id: str):
        raise OSError("synthetic success registration failure")

    monkeypatch.setattr(publication._registry, "record_success", fail_success)
    operations = ReportingOperations(
        storage_root=storage,
        processing=processing,
        publication=publication,
    )
    monkeypatch.setattr(cli, "ReportingOperations", lambda **_kwargs: operations)

    exit_code = cli.main(
        [
            str(_build_completed_audit(tmp_path / "workbook.xlsx")),
            "--output-root",
            str(storage),
        ]
    )
    output = capsys.readouterr()

    assert exit_code == 1
    assert "outcome=none" in output.out
    assert "artifact_history=registered" in output.out
    assert "outcome=success" not in output.out


def test_unexpected_operational_error_is_neutral_and_returns_internal_code(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    def fail_operations(**_kwargs):
        raise RuntimeError("SENSITIVE INTERNAL PATH C:\\private\\secret")

    monkeypatch.setattr(cli, "ReportingOperations", fail_operations)

    exit_code = cli.main(["--list", "--output-root", str(tmp_path / "storage")])
    output = capsys.readouterr()

    assert exit_code == 1
    assert output.out == ""
    assert output.err == "error=No fue posible completar la operación.\n"
    assert "SENSITIVE" not in output.err
    assert "Traceback" not in output.err


def test_reopen_reports_current_loss_and_corruption_without_rewriting_success(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    generated = _run(
        str(_build_completed_audit(tmp_path / "workbook.xlsx")),
        "--output-root",
        str(storage),
    )
    fields = _fields(generated.stdout)
    execution_id = fields["execution_id"]
    artifact = storage / fields["artifact_reference"]
    artifact.write_text("tampered", encoding="utf-8")

    altered = _run("--reopen", execution_id, "--output-root", str(storage))
    artifact.unlink()
    deleted = _run("--reopen", execution_id, "--output-root", str(storage))

    assert altered.returncode == deleted.returncode == 0
    assert _fields(altered.stdout)["outcome"] == "success"
    assert _fields(altered.stdout)["artifact_status"] == "not_integral"
    assert _fields(deleted.stdout)["outcome"] == "success"
    assert _fields(deleted.stdout)["artifact_status"] == "unavailable"
    assert (
        ReportingExecutionRegistry(archive_root=storage).get_execution(execution_id).outcome
        is ExecutionOutcome.SUCCESS
    )


def test_reopen_captured_failure_is_safe_and_successful_as_a_read(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    failed = _run(str(tmp_path / "missing.xlsx"), "--output-root", str(storage))
    execution_id = _fields(failed.stdout)["execution_id"]

    reopened = _run("--reopen", execution_id, "--output-root", str(storage))

    assert reopened.returncode == 0
    fields = _fields(reopened.stdout)
    assert fields["outcome"] == "captured_failure"
    assert fields["failure_category"] == "WORKBOOK_NOT_FOUND"
    assert "Traceback" not in reopened.stdout + reopened.stderr


def test_reopen_missing_or_corrupt_execution_fails_without_raw_history(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    missing = _run("--reopen", "does-not-exist", "--output-root", str(storage))
    workbook = _build_completed_audit(tmp_path / "workbook.xlsx")
    generated = _run(str(workbook), "--output-root", str(storage))
    execution_id = _fields(generated.stdout)["execution_id"]
    record = next(storage.glob("executions/*.json"))
    record.write_text(json.dumps({"execution_id": execution_id}), encoding="utf-8")

    corrupt = _run("--reopen", execution_id, "--output-root", str(storage))

    assert missing.returncode == corrupt.returncode == 4
    assert "Traceback" not in missing.stderr + corrupt.stderr
    assert "execution_contract_identity" not in corrupt.stderr


@pytest.mark.parametrize(
    "hostile_execution_id",
    ("../", "../../x", "/path", "C:\\x", "a/b", "a\\b", ".", ".."),
)
def test_hostile_execution_ids_cannot_escape_operational_storage(
    tmp_path: Path, hostile_execution_id: str
) -> None:
    storage = tmp_path / "storage"

    result = _run("--reopen", hostile_execution_id, "--output-root", str(storage))

    assert result.returncode == 4
    assert result.stdout == ""
    assert result.stderr == "error=No fue posible leer una ejecución durable coherente.\n"
    assert ReportingExecutionRegistry(archive_root=storage).list_executions() == ()


def test_list_reflects_success_and_failure_without_sensitive_fields(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    _run(
        str(_build_completed_audit(tmp_path / "PRIVATE-success.xlsx")),
        "--output-root",
        str(storage),
    )
    _run(str(tmp_path / "PRIVATE-missing.xlsx"), "--output-root", str(storage))

    listed = _run("--list", "--output-root", str(storage))

    assert listed.returncode == 0
    assert "executions=2" in listed.stdout
    assert "outcome=éxito" in listed.stdout
    assert "outcome=fallo capturado" in listed.stdout
    assert "PRIVATE" not in listed.stdout
    assert "artifact_reference" not in listed.stdout


def test_list_empty_storage_is_successful(tmp_path: Path) -> None:
    result = _run("--list", "--output-root", str(tmp_path / "empty"))

    assert result.returncode == 0
    assert result.stdout == "executions=0\n"


def test_retry_rejects_success_and_outcome_absence_without_new_execution(
    tmp_path: Path,
) -> None:
    success_storage = tmp_path / "success-storage"
    success = _run(
        str(_build_completed_audit(tmp_path / "success.xlsx")),
        "--output-root",
        str(success_storage),
    )
    success_id = _fields(success.stdout)["execution_id"]
    success_retry = _run("--retry", success_id, "--output-root", str(success_storage))

    incomplete_storage = tmp_path / "incomplete-storage"
    ReportingProcessingPipeline(
        storage_root=incomplete_storage,
        execution_id_factory=lambda: "incomplete-execution",
    ).execute(
        workbook_reference=_build_completed_audit(tmp_path / "incomplete.xlsx"),
        requested_variant="technical",
        technical_origin="CLI",
    )
    incomplete_retry = _run(
        "--retry",
        "incomplete-execution",
        "--output-root",
        str(incomplete_storage),
    )

    assert success_retry.returncode == incomplete_retry.returncode == 4
    assert len(ReportingExecutionRegistry(archive_root=success_storage).list_executions()) == 1
    assert len(ReportingExecutionRegistry(archive_root=incomplete_storage).list_executions()) == 1


def test_retry_rejects_parent_without_preserved_workbook_and_never_falls_back(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    original = tmp_path / "original.xlsx"
    failed = _run(str(original), "--output-root", str(storage))
    parent_id = _fields(failed.stdout)["execution_id"]
    _build_completed_audit(original)

    retry = _run("--retry", parent_id, "--output-root", str(storage))

    assert retry.returncode == 4
    assert len(ReportingExecutionRegistry(archive_root=storage).list_executions()) == 1
    assert parent_id not in retry.stdout + retry.stderr


def test_retry_rejects_parent_without_preserved_metadata_source_and_never_falls_back(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    metadata = tmp_path / "metadata.json"
    failed = _run(
        str(_build_completed_audit(tmp_path / "workbook.xlsx")),
        "--metadata",
        str(metadata),
        "--output-root",
        str(storage),
    )
    parent_id = _fields(failed.stdout)["execution_id"]
    registry = ReportingExecutionRegistry(archive_root=storage)
    parent_before = registry.get_execution(parent_id)
    metadata.write_text('{"cliente": "must not be read"}', encoding="utf-8")

    retry = _run("--retry", parent_id, "--output-root", str(storage))

    assert retry.returncode == 4
    assert registry.get_execution(parent_id) == parent_before
    assert len(registry.list_executions()) == 1


def test_retry_rejects_missing_and_corrupt_parent_history_without_creating_child(
    tmp_path: Path,
) -> None:
    missing_storage = tmp_path / "missing-storage"
    missing = _run("--retry", "missing-execution", "--output-root", str(missing_storage))

    corrupt_storage = tmp_path / "corrupt-storage"
    failed = _run(
        str(tmp_path / "missing.xlsx"),
        "--output-root",
        str(corrupt_storage),
    )
    parent_id = _fields(failed.stdout)["execution_id"]
    record = next(corrupt_storage.glob("executions/*.json"))
    record.write_text("{invalid", encoding="utf-8")
    corrupted_bytes = record.read_bytes()
    corrupt = _run("--retry", parent_id, "--output-root", str(corrupt_storage))

    assert missing.returncode == corrupt.returncode == 4
    assert ReportingExecutionRegistry(archive_root=missing_storage).list_executions() == ()
    assert list(corrupt_storage.glob("executions/*.json")) == [record]
    assert record.read_bytes() == corrupted_bytes
    assert "Traceback" not in missing.stderr + corrupt.stderr


def test_cli_module_has_no_direct_extractor_renderer_or_metadata_normalizer_dependency() -> None:
    source = Path(SCRIPT).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    called_names = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }

    assert "audit_system.completed_audit_report" not in imported_modules
    assert "audit_system.completed_audit_html" not in imported_modules
    assert "audit_system.executive_report_html" not in imported_modules
    assert "audit_system.reporting_metadata" not in imported_modules
    assert "extract_completed_audit" not in called_names
    assert not any(name.startswith("render_") for name in called_names)
