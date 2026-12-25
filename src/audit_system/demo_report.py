"""Human-readable internal review view for the synthetic demonstration."""

from audit_system.validation_round_trip import ArchivedExecution, ArchivedPackage


def render_demo_markdown(execution: ArchivedExecution, package: ArchivedPackage) -> str:
    """Render archived demo data without reopening or recalculating its input."""

    payload = package.payload
    results = {result["validation_id"]: result for result in payload["validation_results"]}
    match = results["demo.stub.values_match"]
    difference = results["demo.stub.values_differ"]
    marker = results["demo.stub.optional_marker_present"]
    match_evidence = match["synthetic_evidence"]
    difference_evidence = difference["synthetic_evidence"]
    marker_evidence = marker["synthetic_evidence"]
    configuration = execution.configuration
    match_summary = (
        f"Valor observado: {match_evidence['observed_value']}; "
        f"referencia sintética: {match_evidence['reference_value']}."
    )
    difference_summary = (
        f"Valor observado: {difference_evidence['observed_value']}; "
        f"referencia sintética: {difference_evidence['reference_value']}."
    )

    return f"""# Revisión interna — demo técnica provisional

> **{payload["disclaimer"]}**

Este material muestra un flujo técnico con datos inventados. No contiene reglas reales
corporativos ni resultados de una auditoría real.

**COMPLETADA = ejecución técnica contabilizada; no significa aprobación.**

## Qué archivo se procesó

Se procesó `{execution.input_name}`.

El workbook sintético contiene tres casos artificiales: una coincidencia, una diferencia
y un marcador ausente.

- Copia preservada: `{execution.input_reference}`
- SHA-256: `{execution.input_sha256}`

## Qué se observó

### Coincidencia sintética — sin discrepancia observada

Representa una comprobación artificial donde ambos valores coinciden.

- Evidencia sintética: {match_summary}
- Alcance técnico de la comprobación: {match["technical_scope"]}

### Diferencia sintética — discrepancia observada

Representa una comprobación artificial donde los valores son diferentes.

- Evidencia sintética: {difference_summary}
- Alcance técnico de la comprobación: {difference["technical_scope"]}

### Marcador opcional — no ejecutable

La comprobación no pudo ejecutarse porque el caso artificial no incluye el marcador
opcional esperado.

- Evidencia sintética: marcador opcional ausente para `{marker_evidence["case_id"]}`.
- Precondición sintética no cumplida: {marker["unmet_precondition"]}
- Alcance técnico de la comprobación: {marker["technical_scope"]}

## Trazabilidad de la ejecución

- ID: `{execution.execution_id}`
- Estado final: `{execution.status}`
- Inicio: `{execution.started_at.isoformat()}`
- Fin: `{execution.finished_at.isoformat() if execution.finished_at else "—"}`

## Identificadores técnicos provisionales

Estos identificadores pertenecen exclusivamente a la demo y no representan artefactos
aprobados.

- Entrada DEMO: `{configuration.input_contract_version}`
- Comprobaciones DEMO: `{configuration.validation_catalog_version}`
- Procesador DEMO: `{configuration.processor_version}`

## Aclaración final

`COMPLETADA` significa únicamente que las tres comprobaciones sintéticas quedaron
contabilizadas y que el material puede recuperarse. No implica aprobación, rechazo ni
una auditoría real.
"""
