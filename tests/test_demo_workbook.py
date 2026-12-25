from pathlib import Path

from openpyxl import load_workbook

from audit_system.demo_validation import DEMO_DISCLAIMER, generate_demo_workbook


def test_demo_workbook_has_known_synthetic_content(tmp_path: Path) -> None:
    workbook_path = tmp_path / "DEMO_PROTOTIPO_DATOS_SINTETICOS.xlsx"

    generate_demo_workbook(workbook_path)

    workbook = load_workbook(workbook_path, data_only=False)
    assert workbook.sheetnames == ["DEMO_SYNTHETIC_INPUT"]
    worksheet = workbook.active
    assert worksheet["A1"].value == DEMO_DISCLAIMER
    assert list(worksheet.values)[2:] == [
        (
            "demo_case_id",
            "demo_observed_value",
            "demo_reference_value",
            "demo_optional_marker",
        ),
        ("case-match", 10, 10, "present"),
        ("case-difference", 7, 9, "present"),
        ("case-missing-marker", 4, 4, None),
    ]


def test_regenerated_demo_workbooks_have_the_same_logical_content(tmp_path: Path) -> None:
    first_path = tmp_path / "first.xlsx"
    second_path = tmp_path / "second.xlsx"

    generate_demo_workbook(first_path)
    generate_demo_workbook(second_path)

    first = list(load_workbook(first_path).active.values)
    second = list(load_workbook(second_path).active.values)
    assert first == second
