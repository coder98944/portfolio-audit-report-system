"""Pure HTML view over provisional completed-audit report data."""

# ruff: noqa: E501 -- Long lines keep the embedded HTML/CSS legible as rendered markup.

from collections.abc import Mapping
from html import escape

from audit_system.completed_audit_report import CompletedAuditReportData

TECHNICAL_RENDERER_ID = "audit_system.completed-audit-html.render/2"

_OPERATOR_REQUIRED_METADATA = frozenset(
    {
        "tienda",
        "fecha de asignacion",
        "auditor responsable",
        "elaborado por",
        "producto",
        "reporting readiness declared",
    }
)

DISCLAIMER = (
    "Prototipo. Resultados extraídos automáticamente de una auditoría terminada. "
    "No representa un informe certificado."
)

WARNING_PRESENTATION = (
    ("STORED_METRIC_DIFFERENCE", "Diferencias en métricas almacenadas"),
    ("FORMULA_VARIANT", "Variantes de fórmula"),
    ("STORED_VALUE_UNAVAILABLE", "Valores almacenados no disponibles"),
    ("MANUAL_SUMMARY_VALUE", "Valores manuales en resúmenes"),
    ("SUMMARY_ABSENT", "Resúmenes ausentes"),
)


def render_completed_audit_html(
    report: CompletedAuditReportData,
    effective_metadata: Mapping[str, str] | None = None,
) -> str:
    """Render a safe human view without reopening or recalculating the workbook."""

    current = report.current_audit
    cards = "".join(
        _metric_card(label, metric)
        for label, metric in (
            ("Detección de eventos", current.global_metrics.event),
            ("Género", current.global_metrics.gender),
            ("Edad", current.global_metrics.age),
        )
    )
    comparison_differences = {
        section.section_id: sum(
            comparison.difference not in (None, 0.0)
            for comparison in report.stored_metric_comparison
            if comparison.section_id == section.section_id
        )
        for section in current.section_metrics
    }
    section_rows = "".join(
        f"""<tr>
          <td><strong>{escape(section.section_id)}</strong></td><td class="number">{section.reviewed_rows}</td>
          <td class="number metric">{_percentage(section.event.bien_percentage)}</td>
          <td class="number metric">{_percentage(section.gender.bien_percentage)}</td>
          <td class="number metric">{_percentage(section.age.bien_percentage)}</td>
          <td><span class="status">{escape(section.summary_status.capitalize())}</span></td>
          <td class="number">{comparison_differences[section.section_id]}</td>
        </tr>"""
        for section in current.section_metrics
    )
    technical_warnings = (
        "".join(
            f"<li><strong>{escape(warning.code)}</strong> — {escape(warning.message)}</li>"
            for warning in report.warnings
        )
        or "<li>No se detectaron advertencias técnicas.</li>"
    )
    warning_summary = "".join(
        f"<li><span>{label}</span><strong>{sum(warning.code == code for warning in report.warnings)}</strong></li>"
        for code, label in WARNING_PRESENTATION
    )
    provenance = "".join(f"<li>{escape(item)}</li>" for item in report.provenance)
    pending = "".join(f"<li>{escape(field)}</li>" for field in report.pending_metadata)
    operator_context = _operator_context(effective_metadata or {})
    return f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Informe DEMO — Auditoría individual</title>
  <style>
    :root {{ --ink:#172033; --muted:#627087; --brand:#244f7c; --brand-dark:#173754;
      --pale:#eef4fa; --warning:#fff4d6; --line:#d8e0ea; --canvas:#f2f5f8; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; color:var(--ink); background:var(--canvas); font:15px/1.55 Arial,sans-serif; }}
    main {{ max-width:1160px; margin:32px auto; background:white; padding:48px;
      box-shadow:0 12px 36px #24364a18; }}
    header {{ border-bottom:1px solid var(--line); padding-bottom:24px; }}
    .eyebrow {{ margin:0 0 8px; color:var(--brand); font-size:12px; font-weight:bold;
      letter-spacing:.12em; text-transform:uppercase; }}
    h1 {{ margin:0 0 8px; font-size:36px; line-height:1.15; }}
    h2 {{ margin:40px 0 16px; font-size:23px; }}
    .disclaimer {{ margin:24px 0; padding:13px 18px; background:var(--warning);
      border-left:5px solid #d39b22; }}
    .executive {{ padding:26px; color:white; background:linear-gradient(135deg,var(--brand-dark),var(--brand));
      border-radius:12px; }}
    .executive h2 {{ margin:0 0 18px; color:white; }}
    .headline-stats,.cards {{ display:grid; gap:16px; }}
    .headline-stats {{ grid-template-columns:repeat(2,minmax(0,1fr)); margin-bottom:16px; }}
    .headline-stat {{ padding:14px 16px; background:#ffffff13; border:1px solid #ffffff28; border-radius:8px; }}
    .headline-stat strong {{ display:block; font-size:27px; line-height:1.2; }}
    .cards {{ grid-template-columns:repeat(3,minmax(0,1fr)); }}
    .card {{ background:white; color:var(--ink); border-radius:8px; padding:18px; }}
    .card h3 {{ min-height:44px; margin:0 0 4px; font-size:16px; }}
    .percent {{ font-size:31px; font-weight:bold; color:var(--brand); }}
    .method-note {{ margin:16px 0 0; color:#e7f0f7; font-size:13px; }}
    .table-scroll {{ overflow-x:auto; border:1px solid var(--line); border-radius:9px; }}
    table {{ width:100%; min-width:850px; border-collapse:collapse; font-size:14px; }}
    th {{ background:var(--brand); color:white; text-align:left; vertical-align:bottom; }}
    th span {{ font-size:12px; font-weight:normal; opacity:.82; }}
    th,td {{ padding:12px 14px; border-bottom:1px solid var(--line); }}
    tbody tr:nth-child(even) {{ background:#f7f9fb; }} tbody tr:last-child td {{ border-bottom:0; }}
    .number {{ text-align:right; font-variant-numeric:tabular-nums; }} .metric {{ font-weight:bold; }}
    .status {{ display:inline-block; padding:3px 8px; background:var(--pale); border-radius:999px; }}
    ul.distribution {{ max-width:440px; padding:0; list-style:none; }}
    ul.distribution li {{ display:flex; justify-content:space-between; border-bottom:1px solid var(--line); padding:8px; }}
    .muted {{ color:var(--muted); }} code {{ overflow-wrap:anywhere; }}
    .technical-details {{ margin-top:38px; border:1px solid var(--line); border-radius:8px; padding:0 18px; }}
    .technical-details summary {{ margin:0 -18px; padding:16px 18px; color:var(--brand);
      cursor:pointer; font-weight:bold; }}
    .technical-details[open] {{ padding-bottom:18px; }}
    @media(max-width:760px) {{ .cards,.headline-stats {{ grid-template-columns:1fr; }}
      main {{ margin:0; padding:22px; }} h1 {{ font-size:29px; }} .executive {{ padding:20px; }} }}
  </style>
</head>
<body><main>
  <header><p class="eyebrow">Informe DEMO · Auditoría individual</p>
    <h1>Resultados de auditoría completada</h1>
    <p class="muted">Vista ejecutiva de los resultados extraídos.</p></header>
  <p class="disclaimer">{DISCLAIMER}</p>
  {operator_context}
  <section class="executive"><h2>Resumen ejecutivo</h2>
    <div class="headline-stats">
      <div class="headline-stat"><strong>{len(current.section_metrics)} secciones</strong><span>incluidas en el reporte</span></div>
      <div class="headline-stat"><strong>{current.reviewed_rows} filas auditadas</strong><span>detectadas en la fuente</span></div>
    </div>
    <div class="cards">{cards}</div>
    <p class="method-note"><strong>Agregado físico de las filas auditadas detectadas.</strong> No se presenta como KPI oficial.</p>
  </section>
  <h2>Detalle por sección</h2>
  <div class="table-scroll"><table><thead><tr><th>Sección</th><th class="number">Filas</th>
    <th class="number">Detección de eventos<br><span>Correcto</span></th>
    <th class="number">Género<br><span>Correcto</span></th>
    <th class="number">Edad<br><span>Correcto</span></th>
    <th>Resumen original</th><th class="number">Diferencias de métricas</th>
  </tr></thead><tbody>{section_rows}</tbody></table></div>
  <h2>Disponibilidad de atributos</h2>
  <ul><li>Identidad no disponible: <strong>{current.availability.identity_unknown_or_blank}</strong></li>
    <li>Género no disponible: <strong>{current.availability.gender_unknown_or_blank}</strong></li>
    <li>Edad en cero o no disponible: <strong>{current.availability.age_zero_or_blank}</strong></li></ul>
  <h2>Observaciones</h2>
  <p>Con observación: <strong>{current.observations.rows_with_observation}</strong> ·
    Sin observación: <strong>{current.observations.rows_without_observation}</strong> ·
    Observaciones distintas: <strong>{current.observations.distinct_observations}</strong></p>
  <p class="muted">Los textos originales no se incluyen.</p>
  <h2>Resumen de advertencias</h2>
  <p class="muted">Advertencias de trazabilidad y estructura; no representan errores automáticamente.</p>
  <ul class="distribution">{warning_summary}</ul>
  <h2>Metadata pendiente</h2><ul>{pending}</ul>
  <details class="technical-details"><summary>Detalles técnicos y procedencia</summary>
    <h3>Fuente procesada</h3>
    <p><strong>Extracción:</strong> {escape(report.source.extracted_at.isoformat())}<br>
      <strong>Fingerprint SHA-256:</strong> <code>{escape(report.source.sha256)}</code></p>
    <h3>Procedencia</h3><ul>{provenance}</ul>
    <h3>Detalle completo de advertencias</h3><ul>{technical_warnings}</ul>
  </details>
</main></body></html>"""


def _operator_context(metadata: Mapping[str, str]) -> str:
    if not (
        metadata.get("reporting readiness declared") == "true"
        and _OPERATOR_REQUIRED_METADATA <= metadata.keys()
    ):
        return ""
    fields = [
        ("Tienda", metadata["tienda"]),
        ("Producto / servicio", metadata["producto"]),
        ("Fecha de asignación", metadata["fecha de asignacion"]),
    ]
    if "cliente" in metadata:
        fields.append(("Cliente", metadata["cliente"]))
    fields.extend(
        (
            ("Auditor responsable", metadata["auditor responsable"]),
            ("Elaborado por", metadata["elaborado por"]),
            ("Revisado por", "Pendiente"),
        )
    )
    period = tuple(
        metadata[key]
        for key in (
            "fecha de eventos",
            "hora inicio de eventos",
            "hora fin de eventos",
            "timezone de eventos",
        )
        if key in metadata
    )
    if period:
        fields.append(("Periodo de eventos declarado", " · ".join(period)))
    for label, key in (
        ("Motivo de la auditoría", "motivo"),
        ("Alcance informado / declarado", "alcance informado"),
    ):
        if key in metadata:
            fields.append((label, metadata[key]))
    rows = "".join(f"<dt>{escape(label)}</dt><dd>{escape(value)}</dd>" for label, value in fields)
    return f'<section aria-labelledby="context-title"><h2 id="context-title">Contexto declarado</h2><dl>{rows}</dl></section>'


def _metric_card(label, metric) -> str:
    return f"""<section class="card"><h3>{label}</h3>
      <div class="percent">{_percentage(metric.bien_percentage)}</div>
      <div>Correcto: <strong>{metric.bien}</strong></div><div>Con diferencia: <strong>{metric.mal}</strong></div>
      <small>Correcto / filas auditadas detectadas</small></section>"""


def _percentage(value: float) -> str:
    return f"{value:.2f}%".replace(".", ",")
