"""Generate the explicitly synthetic workbook used by the technical demo."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from audit_system.demo_validation import generate_demo_workbook  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output",
        nargs="?",
        type=Path,
        default=Path("artifacts/demo/input/DEMO_PROTOTIPO_DATOS_SINTETICOS.xlsx"),
    )
    args = parser.parse_args()
    generated = generate_demo_workbook(args.output)
    print(f"Workbook DEMO sintético generado: {generated}")


if __name__ == "__main__":
    main()
