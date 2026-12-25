import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

import audit_system.completed_audit_report as current_reporting
from audit_system.completed_audit_report import extract_completed_audit
from audit_system.structured_audit_result import (
    COMPLETED_AUDIT_RESULT_CONTRACT_ID,
    CorruptStructuredResultError,
    MissingResultContractError,
    StructuredResultAlreadyExistsError,
    UnsupportedResultContractError,
    completed_audit_result_from_report,
    read_completed_audit_result,
    write_completed_audit_result,
)
from tests.test_completed_audit_report import _build_completed_audit


def _current_report(tmp_path: Path, *, extracted_at: datetime | None = None):
    return extract_completed_audit(
        _build_completed_audit(tmp_path / "completed-audit.xlsx"),
        extracted_at=extracted_at or datetime(2042, 1, 2, tzinfo=UTC),
    )


def test_current_report_can_be_projected_to_an_independent_durable_snapshot(
    tmp_path: Path,
) -> None:
    report = _current_report(tmp_path)

    record = completed_audit_result_from_report(report)

    assert record.contract_identity == COMPLETED_AUDIT_RESULT_CONTRACT_ID
    assert record.snapshot.current_audit.reviewed_rows == 3
    assert record.snapshot.current_audit.global_metrics.event.bien == 2
    assert len(record.snapshot.current_audit.sections) == 2
    first_section = record.snapshot.current_audit.sections[0]
    assert first_section.observation_notes == ("SENSITIVE OBSERVATION ALPHA",)
    assert first_section.sensor_mac == "SENSITIVE-SENSOR"
    assert first_section.zone_name == "SENSITIVE-ZONE-A"
    assert len(record.snapshot.comparisons) == 13
    assert {warning.code for warning in record.snapshot.warnings} >= {
        "SUMMARY_ABSENT",
        "MANUAL_SUMMARY_VALUE",
    }
    assert record.provenance.source_filename == report.source.filename
    assert record.provenance.source_sha256 == report.source.sha256
    assert record.provenance.extracted_at == report.source.extracted_at
    assert not hasattr(record.snapshot, "pending_metadata")
    assert not hasattr(record.snapshot, "provenance")


def test_durable_round_trip_preserves_every_substantive_result_without_extraction(
    tmp_path: Path,
    monkeypatch,
) -> None:
    record = completed_audit_result_from_report(_current_report(tmp_path))
    destination = tmp_path / "durable-result.json"
    write_completed_audit_result(record, destination)
    monkeypatch.setattr(
        current_reporting,
        "extract_completed_audit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("extractor must not run while reopening")
        ),
    )

    reopened = read_completed_audit_result(destination)

    assert reopened == record
    assert reopened.snapshot.current_audit.global_metrics == (
        record.snapshot.current_audit.global_metrics
    )
    assert reopened.snapshot.current_audit.sections == record.snapshot.current_audit.sections
    assert reopened.snapshot.comparisons == record.snapshot.comparisons
    assert reopened.snapshot.warnings == record.snapshot.warnings
    assert reopened.snapshot.current_audit.availability == (
        record.snapshot.current_audit.availability
    )
    assert reopened.snapshot.current_audit.observations == (
        record.snapshot.current_audit.observations
    )
    assert [section.section_id for section in reopened.snapshot.current_audit.sections] == [
        "SECTION_01",
        "SECTION_02",
    ]
    first_section = reopened.snapshot.current_audit.sections[0]
    assert first_section.observation_notes == ("SENSITIVE OBSERVATION ALPHA",)
    assert first_section.sensor_mac == "SENSITIVE-SENSOR"
    assert first_section.zone_name == "SENSITIVE-ZONE-A"
    assert {item.zone_id for item in reopened.snapshot.comparisons} == {"ZONE_01"}
    assert [
        item.observation_id for item in reopened.snapshot.current_audit.observations.distribution
    ] == ["OBSERVATION_01", "OBSERVATION_02"]


def test_historical_section_snapshots_without_sensor_details_use_safe_defaults(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "historical-result.json"
    write_completed_audit_result(
        completed_audit_result_from_report(_current_report(tmp_path)),
        destination,
    )
    document = json.loads(destination.read_text(encoding="utf-8"))
    for section in document["snapshot"]["current_audit"]["sections"]:
        section.pop("observation_notes")
        section.pop("sensor_mac")
        section.pop("zone_name")
    destination.write_text(json.dumps(document), encoding="utf-8")

    reopened = read_completed_audit_result(destination)

    for section in reopened.snapshot.current_audit.sections:
        assert section.observation_notes == ()
        assert section.sensor_mac == ""
        assert section.zone_name == ""


def test_missing_or_unknown_result_contract_is_rejected(tmp_path: Path) -> None:
    destination = tmp_path / "result.json"
    record = completed_audit_result_from_report(_current_report(tmp_path))
    write_completed_audit_result(record, destination)
    document = json.loads(destination.read_text(encoding="utf-8"))

    del document["contract_identity"]
    destination.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(MissingResultContractError, match="no contract identity"):
        read_completed_audit_result(destination)

    document["contract_identity"] = "external.audit-result/2042"
    destination.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(UnsupportedResultContractError, match="Unsupported"):
        read_completed_audit_result(destination)


def test_corrupt_or_incomplete_result_never_reopens_as_a_partial_snapshot(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "result.json"
    record = completed_audit_result_from_report(_current_report(tmp_path))
    write_completed_audit_result(record, destination)
    document = json.loads(destination.read_text(encoding="utf-8"))
    del document["snapshot"]["current_audit"]["availability"]
    destination.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptStructuredResultError, match="corrupt or incomplete"):
        read_completed_audit_result(destination)

    destination.write_text("{malformed", encoding="utf-8")
    with pytest.raises(CorruptStructuredResultError, match="cannot be read"):
        read_completed_audit_result(destination)


@pytest.mark.parametrize("location", ["root", "nested", "warning"])
def test_unknown_fields_are_rejected_at_every_durable_contract_level(
    tmp_path: Path,
    location: str,
) -> None:
    destination = tmp_path / "result.json"
    write_completed_audit_result(
        completed_audit_result_from_report(_current_report(tmp_path)),
        destination,
    )
    document = json.loads(destination.read_text(encoding="utf-8"))

    if location == "root":
        target = document
    elif location == "nested":
        target = document["snapshot"]["current_audit"]["availability"]
    else:
        target = document["snapshot"]["warnings"][0]
    target["unexpected_field"] = "synthetic"
    destination.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CorruptStructuredResultError, match="corrupt or incomplete"):
        read_completed_audit_result(destination)


def test_semantic_equivalence_excludes_provenance_storage_and_warning_wording(
    tmp_path: Path,
) -> None:
    report = _current_report(tmp_path)
    changed_warning = replace(
        report.warnings[0],
        message="Redacción presentacional alternativa.",
    )
    changed_provenance_report = replace(
        report,
        source=replace(
            report.source,
            filename="different-physical-name.xlsx",
            sha256="f" * 64,
            extracted_at=datetime(2099, 12, 31, tzinfo=UTC),
        ),
        warnings=(changed_warning, *report.warnings[1:]),
    )
    first = completed_audit_result_from_report(report)
    second = completed_audit_result_from_report(changed_provenance_report)
    first_path = tmp_path / "location-a" / "result.json"
    second_path = tmp_path / "location-b" / "renamed-result.json"
    write_completed_audit_result(first, first_path)
    write_completed_audit_result(second, second_path)

    reopened_first = read_completed_audit_result(first_path)
    reopened_second = read_completed_audit_result(second_path)

    assert reopened_first != reopened_second
    assert reopened_first.provenance != reopened_second.provenance
    assert reopened_first.snapshot.warnings != reopened_second.snapshot.warnings
    assert reopened_first.semantically_equivalent_to(reopened_second)
    assert reopened_second.semantically_equivalent_to(reopened_first)


def test_warning_semantics_use_only_structured_source_fields(
    tmp_path: Path,
) -> None:
    report = _current_report(tmp_path)
    warning_index = next(
        index for index, item in enumerate(report.warnings) if item.section_id is not None
    )
    warning = report.warnings[warning_index]
    reworded = replace(
        warning,
        message="Texto completamente diferente, sin la gramática anterior.",
    )
    coincidental_phrase = replace(
        warning,
        message="Comentario humano casual para metric_name.",
    )
    different_code = replace(warning, code=f"{warning.code}_CHANGED")
    different_section = replace(warning, section_id=f"{warning.section_id}_CHANGED")

    def with_warning(replacement):
        return replace(
            report,
            warnings=report.warnings[:warning_index]
            + (replacement,)
            + report.warnings[warning_index + 1 :],
        )

    original = completed_audit_result_from_report(report)
    reworded_result = completed_audit_result_from_report(with_warning(reworded))
    coincidental_result = completed_audit_result_from_report(with_warning(coincidental_phrase))
    different_code_result = completed_audit_result_from_report(with_warning(different_code))
    different_section_result = completed_audit_result_from_report(with_warning(different_section))

    assert not hasattr(original.snapshot.warnings[warning_index], "metric")
    assert original.semantically_equivalent_to(reworded_result)
    assert original.semantically_equivalent_to(coincidental_result)
    assert not original.semantically_equivalent_to(different_code_result)
    assert not original.semantically_equivalent_to(different_section_result)


@pytest.mark.parametrize(
    "collection",
    ["sections", "comparisons", "warnings", "distribution", "frequencies"],
)
def test_semantic_equivalence_ignores_non_semantic_collection_order(
    tmp_path: Path,
    collection: str,
) -> None:
    original = completed_audit_result_from_report(_current_report(tmp_path))
    snapshot = original.snapshot
    current = snapshot.current_audit

    if collection == "sections":
        reordered = replace(
            original,
            snapshot=replace(
                snapshot,
                current_audit=replace(current, sections=current.sections[::-1]),
            ),
        )
    elif collection == "comparisons":
        reordered = replace(
            original,
            snapshot=replace(snapshot, comparisons=snapshot.comparisons[::-1]),
        )
    elif collection == "warnings":
        reordered = replace(
            original,
            snapshot=replace(snapshot, warnings=snapshot.warnings[::-1]),
        )
    elif collection == "distribution":
        reordered = replace(
            original,
            snapshot=replace(
                snapshot,
                current_audit=replace(
                    current,
                    observations=replace(
                        current.observations,
                        distribution=current.observations.distribution[::-1],
                    ),
                ),
            ),
        )
    else:
        first_section = replace(
            current.sections[0],
            observation_frequencies=(3, 1, 2, 1),
        )
        original = replace(
            original,
            snapshot=replace(
                snapshot,
                current_audit=replace(
                    current,
                    sections=(first_section, *current.sections[1:]),
                ),
            ),
        )
        reordered = replace(
            original,
            snapshot=replace(
                original.snapshot,
                current_audit=replace(
                    original.snapshot.current_audit,
                    sections=(
                        replace(first_section, observation_frequencies=(1, 3, 1, 2)),
                        *current.sections[1:],
                    ),
                ),
            ),
        )

    assert reordered != original
    assert original.semantically_equivalent_to(reordered)
    assert reordered.semantically_equivalent_to(original)


def test_substantive_change_breaks_semantic_equivalence(tmp_path: Path) -> None:
    original = completed_audit_result_from_report(_current_report(tmp_path))
    availability = original.snapshot.current_audit.availability
    changed_current = replace(
        original.snapshot.current_audit,
        availability=replace(
            availability,
            identity_unknown_or_blank=availability.identity_unknown_or_blank + 1,
        ),
    )
    changed = replace(
        original,
        snapshot=replace(original.snapshot, current_audit=changed_current),
    )

    assert not original.semantically_equivalent_to(changed)
    assert not changed.semantically_equivalent_to(original)


def test_persistence_never_overwrites_an_existing_historical_result(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "result.json"
    original = completed_audit_result_from_report(_current_report(tmp_path))
    changed = replace(
        original,
        provenance=replace(original.provenance, source_filename="other.xlsx"),
    )
    write_completed_audit_result(original, destination)
    original_bytes = destination.read_bytes()

    with pytest.raises(StructuredResultAlreadyExistsError, match="already exists"):
        write_completed_audit_result(changed, destination)

    assert destination.read_bytes() == original_bytes
    assert read_completed_audit_result(destination) == original
