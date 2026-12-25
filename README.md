# Audit Report System

A local, reproducible reporting application for completed sensor-data audits, built as an independent programming portfolio project. It turns audited Excel workbooks into structured metrics and printable HTML reports. The interface and reports are in Spanish.

## What it demonstrates

- Workbook validation and deterministic processing (Python, pandas and openpyxl).
- A local FastAPI web interface, with Jinja2 technical and executive HTML reports.
- Durable execution history, input fingerprints, failure capture and explicit retries.
- Synthetic test fixtures, automated regression tests and Docker packaging.

The public edition uses fictional examples and illustrative thresholds; it does not certify accuracy or determine whether an operational service is acceptable. It includes no original customer data, internal workflow documentation, company branding or operational credentials.

## Run locally with Docker

Install Docker Desktop (Windows/macOS) or Docker Engine with Compose (Linux).

```bash
docker compose up --build -d
```

Open [http://localhost:8765/audits/new](http://localhost:8765/audits/new). The service is bound to loopback. To stop:

```bash
docker compose down
```

Reports and execution artifacts are stored locally in the ignored `artifacts/` directory.

## Run with Python

Python 3.12+ and [uv](https://docs.astral.sh/uv/) are required.

```bash
uv sync --locked
uv run python scripts/start_operator_experience.py
```

## Try the synthetic demo

```bash
uv run python scripts/generate_demo_workbook.py
uv run python scripts/run_demo_validation.py
```

This technical demo generates an artificial workbook, records validation results and reopens a durable execution. It does not ingest operational data.

The completed-audit reporting interface accepts a different workbook format. To generate a synthetic example for that interface:

```bash
uv run python scripts/generate_sample_audit.py
```

Upload `artifacts/demo/completed-audit.xlsx` in the local web interface. Or generate a report directly:

```bash
uv run python scripts/run_completed_audit_report.py artifacts/demo/completed-audit.xlsx --template executive
```

## Tests

```bash
uv run pytest
uv run ruff check .
```

## License

MIT. Third-party dependencies retain their respective licenses.
