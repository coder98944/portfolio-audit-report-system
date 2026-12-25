"""Generate a fictional completed-audit workbook for the public demo."""

from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
HEADERS = (
    "track_id",
    "identity",
    "gender",
    "age",
    "mac_sensor",
    "zone_name",
    "eventinfo_type",
    "event_type",
    "event_time",
)
AUDIT_HEADERS = ("audit_event", "audit_gender", "age_audit", "observations")


def main() -> None:
    workbook = Workbook()
    source = workbook.active
    source.title = "source"
    source.append(HEADERS)
    for index in range(1, 13):
        zone = "DEMO-ZONE-A" if index <= 6 else "DEMO-ZONE-B"
        source.append(
            (
                f"DEMO-TRACK-{index}",
                f"DEMO-ID-{index}",
                "Female",
                30,
                "DEMO-SENSOR",
                zone,
                "Enter",
                "Flow",
                datetime(2042, 1, 1, 10, index),
            )
        )
    for zone, rows in [
        ("DEMO-ZONE-A", list(source.values)[1:7]),
        ("DEMO-ZONE-B", list(source.values)[7:]),
    ]:
        section = workbook.create_sheet(zone)
        section.append((*HEADERS, *AUDIT_HEADERS))
        for index, row in enumerate(rows):
            section.append(
                (
                    *row,
                    "Mal" if index == 0 else "Bien",
                    "Bien",
                    "Mal" if index == 1 else "Bien",
                    "Fictional observation" if index == 0 else "",
                )
            )
    target = ROOT / "artifacts" / "demo" / "completed-audit.xlsx"
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target)
    print(target)


if __name__ == "__main__":
    main()
