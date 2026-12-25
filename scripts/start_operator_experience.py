"""Start the local Operator Experience with safe user-facing failures."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def _run() -> int:
    try:
        from audit_system.operator_runtime import main
    except Exception:
        print(
            "No fue posible iniciar Operator Experience. El entorno local no está preparado.",
            file=sys.stderr,
        )
        return 1
    return main()


if __name__ == "__main__":
    raise SystemExit(_run())
