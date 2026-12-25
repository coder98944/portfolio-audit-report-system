"""Pure, print-ready executive HTML view for completed-audit report data."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from audit_system.completed_audit_report import (
    CompletedAuditReportData,
    CurrentAuditMetrics,
    SectionMetrics,
)
from audit_system.reporting_metadata import (
    normalize_metadata_key,
    normalize_reporting_metadata,
)

EXECUTIVE_RENDERER_ID = "audit_system.executive-report-html.render/3"

PENDING = "Información pendiente"
WARNING_PRESENTATION = (
    ("STORED_METRIC_DIFFERENCE", "Diferencias en métricas almacenadas"),
    ("FORMULA_VARIANT", "Variantes de fórmula"),
    ("STORED_VALUE_UNAVAILABLE", "Valores almacenados no disponibles"),
    ("MANUAL_SUMMARY_VALUE", "Resúmenes con valores manuales"),
    ("SUMMARY_ABSENT", "Resúmenes ausentes"),
)
METADATA_FIELDS = (
    ("Cliente", ("cliente",)),
    ("Tienda", ("tienda",)),
    ("Producto", ("producto",)),
    ("Periodo", ("periodo",)),
    ("Fecha de auditoría", ("fecha de auditoría",)),
    ("Motivo", ("motivo",)),
    ("Auditor / elaborado por", ("auditor / elaborado por", "auditor", "elaborado por")),
    ("Revisado por", ("revisado por",)),
)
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
_DECLARED_EVENT_PERIOD_FIELDS = (
    "fecha de eventos",
    "hora inicio de eventos",
    "hora fin de eventos",
    "timezone de eventos",
)
_TEMPLATE_NAME = "reports/executive/executive_report.html.jinja"
# Synthetic demo thresholds, not an operational SLA.
_COMPLIANCE_THRESHOLDS = dict.fromkeys(("event", "identity", "gender", "age"), 90.0)
_ATTRIBUTE_CONFIG = {
    "identity": {
        "label": "Cobertura Identity",
    },
    "gender": {
        "label": "Precisión de género",
    },
    "age": {
        "label": "Precisión de edad",
    },
}
_ATTRIBUTE_METHODS = _ATTRIBUTE_CONFIG
_TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).with_name("operator_web") / "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def render_executive_report_html(
    report: CompletedAuditReportData,
    metadata: Mapping[str, str] | None = None,
) -> str:
    return _render_executive_report_html(report, _normalized_metadata(metadata))


def render_executive_report_html_from_effective_metadata(
    report: CompletedAuditReportData,
    effective_metadata: Mapping[str, str],
) -> str:
    """Render already-frozen V3 metadata without interpreting it again."""

    return _render_executive_report_html(report, dict(effective_metadata))


def _render_executive_report_html(
    report: CompletedAuditReportData,
    supplied: Mapping[str, str],
) -> str:
    """Render six Letter pages without reopening or recalculating the workbook."""

    current = report.current_audit
    client = _metadata_value(supplied, ("cliente",))
    tienda = _metadata_value(supplied, ("tienda",))
    fecha = _metadata_value(
        supplied, ("fecha de auditoría", "fecha de asignacion", "fecha de eventos")
    )
    if client != PENDING:
        header_title = f"Informe de Auditoría · {client}"
    elif tienda != PENDING:
        header_title = f"Informe de Auditoría · {tienda}"
    else:
        header_title = "Informe de Auditoría"

    header_date = fecha if fecha != PENDING else report.source.extracted_at.strftime("%Y-%m-%d")
    custom_summary = _metadata_value(supplied, ("resumen ejecutivo", "resumen_ejecutivo"))
    if custom_summary != PENDING and custom_summary.strip():
        paragraphs = [p.strip() for p in custom_summary.split("\n\n") if p.strip()]
        if len(paragraphs) == 1 and "\n" in paragraphs[0]:
            paragraphs = [p.strip() for p in paragraphs[0].splitlines() if p.strip()]
        if len(paragraphs) >= 2:
            exec_p1 = paragraphs[0]
            exec_p2 = " ".join(paragraphs[1:])
        elif len(paragraphs) == 1:
            exec_p1 = paragraphs[0]
            exec_p2 = ""
        else:
            exec_p1, exec_p2 = _generate_executive_summary_paragraphs(current)
    else:
        exec_p1, exec_p2 = _generate_executive_summary_paragraphs(current)
    operator_request = (
        supplied.get("reporting readiness declared") == "true"
        and _OPERATOR_REQUIRED_METADATA <= supplied.keys()
    )
    metadata_rows = (
        _operator_metadata_rows(supplied)
        if operator_request
        else tuple(
            {"label": label, "value": _metadata_value(supplied, aliases)}
            for label, aliases in METADATA_FIELDS
        )
    )
    warning_counts = {item.code: item.count for item in report.warning_counts}
    pending_items = (
        ("Revisado por",) if operator_request else _pending_information(report, supplied)
    )
    pending_rows = tuple(
        f"{item} — {'Pendiente' if operator_request else PENDING}" for item in pending_items
    ) or ("No hay información pendiente declarada.",)
    technical_warnings = tuple(
        {
            "code": warning.code,
            "section_id": warning.section_id or "GENERAL",
            "message": warning.message,
        }
        for warning in report.warnings
    ) or (
        {
            "code": "",
            "section_id": "",
            "message": "No se detectaron advertencias técnicas.",
        },
    )
    sections = tuple(_section_presentation(section) for section in current.section_metrics)
    visual_evidence = _parse_visual_evidence(supplied)
    visual_evidence_count = len(visual_evidence)
    evidence_grid_class = _evidence_grid_class(visual_evidence_count)
    return _TEMPLATES.get_template(_TEMPLATE_NAME).render(
        header_client=f" · {client}" if client != PENDING else "",
        header_title=header_title,
        header_date=header_date,
        executive_summary_p1=exec_p1,
        executive_summary_p2=exec_p2,
        metadata_rows=metadata_rows,
        visual_evidence=visual_evidence,
        visual_evidence_count=visual_evidence_count,
        evidence_grid_class=evidence_grid_class,
        summary=(
            f"Se procesaron {current.reviewed_rows} filas auditadas distribuidas en "
            f"{current.section_count} secciones."
        ),
        event_hero=_event_hero(current),
        attribute_cards=_attribute_cards(current),
        action_plan=_curate_action_plan(current),
        sections=sections,
        has_previous_audit=any(
            s.get("previous_audit") not in (None, "", "No aplica") for s in sections
        ),
        total_store_label=(
            tienda if tienda != PENDING else (client if client != PENDING else "Total consolidado")
        ),
        total_event_observation=(
            "Desempeño sobre estándar"
            if current.global_metrics.event.bien_percentage >= _COMPLIANCE_THRESHOLDS["event"]
            else "Requiere plan de acción"
        ),
        total_reviewed_rows=current.reviewed_rows,
        total_event_bien=current.global_metrics.event.bien,
        total_event_percentage=_percentage(current.global_metrics.event.bien_percentage),
        total_gender_bien=current.global_metrics.gender.bien,
        total_gender_percentage=_percentage(current.global_metrics.gender.bien_percentage),
        total_age_bien=current.global_metrics.age.bien,
        total_age_percentage=_percentage(current.global_metrics.age.bien_percentage),
        total_identity_available=current.identity_available,
        total_identity_percentage=_percentage(current.identity_percentage),
        total_demographic_observations=(
            (
                "Identity: Desempeño sobre estándar"
                if current.identity_percentage >= _COMPLIANCE_THRESHOLDS["identity"]
                else "Identity: Mejora Desempeño"
            ),
            (
                "Género: Desempeño sobre estándar"
                if current.global_metrics.gender.bien_percentage >= _COMPLIANCE_THRESHOLDS["gender"]
                else "Género: Mejora Desempeño"
            ),
            (
                "Edad: Desempeño sobre estándar"
                if current.global_metrics.age.bien_percentage >= _COMPLIANCE_THRESHOLDS["age"]
                else "Edad: Mejora Desempeño"
            ),
        ),
        total_observation_summary=(
            f"{current.observations.distinct_observations} observaciones distintas"
        ),
        total_event_evaluation=_qualitative_evaluation(
            current.global_metrics.event.bien_percentage
        ),
        event_conclusion=_event_conclusion_text(current),
        demographic_conclusion=_demographic_conclusion_text(current),
        warning_rows=tuple(
            {"label": label, "count": warning_counts.get(code, 0)}
            for code, label in WARNING_PRESENTATION
        ),
        pending_rows=pending_rows,
        extracted_at=report.source.extracted_at.isoformat(),
        source_sha256=report.source.sha256,
        provenance=report.provenance,
        technical_warnings=technical_warnings,
        store_technical_sheet=_store_technical_sheet(current, supplied, header_date),
        sensor_technical_sheet=_sensor_technical_sheet(current),
        store_technical_rows=_store_technical_rows(current, supplied),
        sensor_rows=_sensor_technical_sheet(current),
    )


def _event_hero(current: CurrentAuditMetrics) -> dict[str, object]:
    metrics = current.global_metrics
    percentage = metrics.event.bien_percentage
    complies = percentage >= _COMPLIANCE_THRESHOLDS["event"]
    status_text = (
        "El resultado alcanza el umbral demostrativo; no acredita aptitud de servicio."
        if complies
        else ("El resultado no alcanza el umbral demostrativo y no acredita aptitud de servicio.")
    )
    return {
        "label": "Precisión consolidada de eventos",
        "percentage": _percentage(percentage),
        "complies": complies,
        "compliance": _compliance_badge("event", percentage),
        "status_class": "compliant" if complies else "noncompliant",
        "status_text": status_text,
        "facts": (
            {"label": "Correcto", "value": metrics.event.bien},
            {"label": "Con diferencia", "value": metrics.event.mal},
            {"label": "Denominador", "value": f"{current.reviewed_rows} filas"},
        ),
    }


def _store_technical_rows(current, supplied: Mapping[str, str]) -> tuple[dict[str, object], ...]:
    client = _metadata_value(supplied, ("cliente",))
    rows: list[dict[str, object]] = []
    if client != PENDING:
        rows.append({"label": "Cliente", "value": client})
    rows.extend(
        (
            {"label": "Tienda", "value": _metadata_value(supplied, ("tienda",))},
            {"label": "Periodo", "value": _declared_period(supplied)},
            {"label": "Total eventos", "value": current.reviewed_rows},
            {"label": "Fuente de datos", "value": "Libro de auditoría completada"},
            {"label": "Ground truth", "value": "Filas auditadas detectadas"},
        )
    )
    if "motivo" in supplied:
        rows.append({"label": "Motivo", "value": supplied["motivo"]})
    if "alcance informado" in supplied:
        rows.append({"label": "Alcance", "value": supplied["alcance informado"]})
    return tuple(rows)


def _store_technical_sheet(
    current: CurrentAuditMetrics,
    supplied: Mapping[str, str],
    header_date: str,
) -> tuple[dict[str, object], ...]:
    client = _metadata_value(supplied, ("cliente",))
    tienda = _metadata_value(supplied, ("tienda",))

    fecha_eventos = supplied.get("fecha de eventos")
    hora_inicio = supplied.get("hora inicio de eventos")
    hora_fin = supplied.get("hora fin de eventos")
    periodo_directo = _metadata_value(supplied, ("periodo",))

    if fecha_eventos and hora_inicio and hora_fin:
        periodo_analizado = f"{fecha_eventos} · {hora_inicio} - {hora_fin}"
        horario_auditado = f"{hora_inicio} - {hora_fin}"
    elif periodo_directo != PENDING:
        periodo_analizado = periodo_directo
        horario_auditado = (
            f"{hora_inicio} - {hora_fin}" if hora_inicio and hora_fin else "No especificado"
        )
    else:
        periodo_analizado = _declared_period(supplied)
        horario_auditado = (
            f"{hora_inicio} - {hora_fin}" if hora_inicio and hora_fin else "No especificado"
        )

    sensor_count = len(current.section_metrics)
    camera_count = len(
        {section.zone_name or section.section_id for section in current.section_metrics}
    )
    if camera_count > 0 and camera_count != sensor_count:
        camaras_sensores = f"{camera_count} cámaras · {sensor_count} sensores"
    else:
        camaras_sensores = f"{sensor_count} cámaras · {sensor_count} sensores"

    return (
        {
            "label": "Cliente",
            "value": client,
            "is_methodology": False,
        },
        {
            "label": "Tienda / unidad",
            "value": (tienda if tienda != PENDING else (client)),
            "is_methodology": False,
        },
        {
            "label": "Periodo analizado",
            "value": periodo_analizado,
            "is_methodology": False,
        },
        {
            "label": "Fecha de informe",
            "value": header_date,
            "is_methodology": False,
        },
        {
            "label": "Horario auditado",
            "value": horario_auditado,
            "is_methodology": False,
        },
        {
            "label": "Cámaras / sensores",
            "value": camaras_sensores,
            "is_methodology": False,
        },
        {
            "label": "Total eventos auditados",
            "value": str(current.reviewed_rows),
            "is_methodology": False,
        },
        {
            "label": "Muestra auditada",
            "value": str(current.reviewed_rows),
            "is_methodology": False,
        },
        {
            "label": "Fuente de datos",
            "value": (
                "Grabaciones de video de los sensores People counting demo e "
                "ingesta de datos del sistema"
            ),
            "is_methodology": True,
        },
        {
            "label": "Ground truth",
            "value": ("Revisión manual de video realizada por el auditor de calidad de datos."),
            "is_methodology": True,
        },
    )


def _sensor_technical_sheet(current: CurrentAuditMetrics) -> tuple[dict[str, object], ...]:
    rows = []
    for index, section in enumerate(current.section_metrics, start=1):
        unit = section.zone_name or section.section_id
        nomenclature = section.section_id
        sensor_mac = section.sensor_mac
        id_sensor = sensor_mac if sensor_mac and sensor_mac != "No disponible" else "Pendiente"
        model = getattr(section, "sensor_model", None) or (
            section.model
            if hasattr(section, "model") and section.model != "No disponible"
            else "No disponible"
        )
        rows.append(
            {
                "number": index,
                "unit": unit,
                "nomenclature": nomenclature,
                "id_sensor": id_sensor,
                "model": model,
                "zone": section.zone_name or "No disponible",
                "mac": section.sensor_mac or "No disponible",
            }
        )
    return tuple(rows)


def _attribute_cards(current: CurrentAuditMetrics) -> tuple[dict[str, object], ...]:
    values = {
        "identity": (
            current.identity_percentage,
            current.identity_available,
            "sin Identity",
        ),
        "gender": (
            current.global_metrics.gender.bien_percentage,
            current.global_metrics.gender.bien,
            "con discrepancia",
        ),
        "age": (
            current.global_metrics.age.bien_percentage,
            current.global_metrics.age.bien,
            "fuera de rango",
        ),
    }
    cards = []
    for key, (percentage, numerator, deficit_label) in values.items():
        badge = _compliance_badge(key, percentage)
        deficit = current.reviewed_rows - numerator
        deficit_text = (
            f"0 {deficit_label} ({current.reviewed_rows} de {current.reviewed_rows})"
            if deficit == 0
            else f"{deficit} {deficit_label} ({numerator} de {current.reviewed_rows})"
        )
        cams_text, causes_text = _metric_camera_diagnostics(key, current)
        cards.append(
            {
                "key": key,
                "label": _ATTRIBUTE_CONFIG[key]["label"],
                "percentage": _percentage(percentage),
                "fraction": f"{numerator} / {current.reviewed_rows}",
                "fraction_text": f"{numerator} de {current.reviewed_rows} eventos auditados",
                "deficit_text": deficit_text,
                "critical_cameras_text": cams_text,
                "possible_causes_text": causes_text,
                "compliance": badge,
                "status": badge["status"],
            }
        )
    return tuple(cards)


def _section_metric_pct(section: SectionMetrics, key: str) -> float:
    if key == "identity":
        return section.identity_percentage
    if key == "gender":
        return section.gender.bien_percentage
    return section.age.bien_percentage


def _metric_camera_diagnostics(key: str, current: CurrentAuditMetrics) -> tuple[str, str]:
    threshold = _COMPLIANCE_THRESHOLDS[key]
    deficit_sections = [
        s
        for s in sorted(current.section_metrics, key=lambda s: _section_metric_pct(s, key))
        if _section_metric_pct(s, key) < threshold
    ]
    if deficit_sections:
        cams = [s.zone_name or s.section_id for s in deficit_sections[:3]]
        cameras_text = ", ".join(cams)
        notes: list[str] = []
        for s in deficit_sections:
            for note in s.observation_notes:
                if note and note not in notes:
                    notes.append(note)
        causes_text = ", ".join(notes[:2]) if notes else "Sin observaciones registradas"
    else:
        cameras_text = f"Ninguna (todas ≥ {int(threshold)}%)"
        causes_text = "Sin observaciones registradas"

    return cameras_text, causes_text


def _compliance_badge(metric: str, percentage: float) -> dict[str, str]:
    complies = percentage >= _COMPLIANCE_THRESHOLDS[metric]
    return {
        "class_suffix": " compliant" if complies else " noncompliant",
        "label": "Cumple" if complies else "No cumple",
        "status": "compliant" if complies else "noncompliant",
    }


def _curate_action_plan(current: CurrentAuditMetrics) -> tuple[dict[str, str], ...]:
    """Curate prioritized unit actions focusing on sections requiring intervention."""
    scored_sections: list[tuple[int, float, SectionMetrics]] = []
    for section in current.section_metrics:
        if section.event.bien_percentage < _COMPLIANCE_THRESHOLDS["event"]:
            prio = 1
        elif (
            section.event.bien_percentage < 98.0
            or section.age.bien_percentage < _COMPLIANCE_THRESHOLDS["age"]
            or section.gender.bien_percentage < _COMPLIANCE_THRESHOLDS["gender"]
        ):
            prio = 2
        elif section.observation_notes:
            prio = 3
        else:
            prio = 4
        scored_sections.append((prio, section.event.bien_percentage, section))

    scored_sections.sort(key=lambda item: (item[0], item[1]))
    selected = scored_sections[:4] if len(scored_sections) > 4 else scored_sections

    items: list[dict[str, str]] = []
    for prio, _pct, section in selected:
        unit_label = section.zone_name or section.section_id
        observations = " · ".join(section.observation_notes)
        if observations:
            action = f"Revisar {observations} y calibrar la unidad para asegurar estabilidad."
            action_summary = f"revisar {observations.lower()} en {unit_label}"
        elif prio == 1:
            action = (
                "Revisar los casos de pérdida o reasignación de track y ajustar la "
                "configuración del sensor."
            )
            action_summary = f"revisar track y configuración en {unit_label}"
        elif prio == 2:
            action = (
                "Mantener la zona en observación y validar técnicamente oportunidades de mejora."
            )
            action_summary = f"validar oportunidades de mejora en {unit_label}"
        else:
            action = "Mantener el seguimiento de precisión y monitoreo continuo sin bloqueantes."
            action_summary = f"mantener seguimiento en {unit_label}"

        color = "Rojo" if prio == 1 else ("Amarillo" if prio in (2, 3) else "Verde")
        priority_class = "red" if prio == 1 else ("yellow" if prio in (2, 3) else "green")
        evaluation = _qualitative_evaluation(section.event.bien_percentage)["label"]

        items.append(
            {
                "unit": section.section_id,
                "zone_name": unit_label,
                "color": color,
                "priority_class": priority_class,
                "class_suffix": f" {priority_class}",
                "evaluation": evaluation,
                "action": action,
                "action_summary": action_summary,
            }
        )

    return tuple(items)


def _generate_executive_summary_paragraphs(
    current: CurrentAuditMetrics,
) -> tuple[str, str]:
    """Deterministically generate the two executive synthesis paragraphs for Page 2."""
    event_pct = current.global_metrics.event.bien_percentage
    complies = event_pct >= _COMPLIANCE_THRESHOLDS["event"]

    if complies:
        verdict = (
            f"El resultado supera el umbral demostrativo; la precisión "
            f"consolidada de eventos es {_percentage(event_pct)} "
            f"({current.global_metrics.event.bien} de {current.reviewed_rows})."
        )
    else:
        verdict = (
            f"El resultado no supera el umbral demostrativo; la precisión "
            f"consolidada de eventos es {_percentage(event_pct)} "
            f"({current.global_metrics.event.bien} de {current.reviewed_rows})."
        )

    demographic_synthesis = (
        f"La cobertura Identity consolidada es de {_percentage(current.identity_percentage)}, "
        f"con una precisión de género de "
        f"{_percentage(current.global_metrics.gender.bien_percentage)} "
        f"y de edad de {_percentage(current.global_metrics.age.bien_percentage)}."
    )

    top_zones = [
        section.zone_name or section.section_id
        for section in current.section_metrics
        if section.event.bien_percentage >= _COMPLIANCE_THRESHOLDS["event"]
    ]
    if len(top_zones) == len(current.section_metrics) and top_zones:
        zones_sentence = (
            "En precisión de eventos, todas las zonas evaluadas alcanzaron o "
            "superaron el umbral demostrativo."
        )
    elif top_zones:
        zones_sentence = f"Las zonas con desempeño destacado son {', '.join(top_zones)}."
    else:
        zones_sentence = (
            "Ninguna zona individual superó el umbral demostrativo del 90% en la muestra evaluada."
        )

    scope_sentence = (
        f"Se procesaron {current.reviewed_rows} filas auditadas distribuidas en "
        f"{current.section_count} secciones."
    )
    p1 = f"{verdict} {scope_sentence} {demographic_synthesis} {zones_sentence}"

    event_gaps = [
        f"{section.zone_name or section.section_id} ({_percentage(section.event.bien_percentage)})"
        for section in sorted(current.section_metrics, key=lambda s: s.event.bien_percentage)
        if section.event.bien_percentage < _COMPLIANCE_THRESHOLDS["event"]
    ]

    age_gaps = [
        f"{section.zone_name or section.section_id} ({_percentage(section.age.bien_percentage)})"
        for section in sorted(current.section_metrics, key=lambda s: s.age.bien_percentage)
        if section.age.bien_percentage < _COMPLIANCE_THRESHOLDS["age"]
    ]

    if event_gaps:
        gap_phrase = (
            f"Las principales brechas de precisión de eventos se concentran en "
            f"{', '.join(event_gaps)}; "
        )
    else:
        gap_phrase = (
            "No se registraron brechas críticas en la precisión de eventos "
            "(< 90%, umbral demostrativo); "
        )

    if age_gaps:
        gap_phrase += f"además, la precisión de edad es baja en {', '.join(age_gaps[:3])}. "
    else:
        gap_phrase += "la precisión demográfica se mantuvo dentro de rangos aceptables. "

    action_items = _curate_action_plan(current)
    if action_items:
        action_summaries = [item["action_summary"] for item in action_items[:3]]
        action_phrase = f"El plan de acción prioriza {', '.join(action_summaries)}."
    else:
        action_phrase = (
            "El plan de acción prioriza mantener el seguimiento continuo y calibración preventiva."
        )

    p2 = f"{gap_phrase}{action_phrase}"

    return p1, p2


def _event_conclusion_text(current: CurrentAuditMetrics) -> str:
    metrics = current.global_metrics.event
    complies = metrics.bien_percentage >= _COMPLIANCE_THRESHOLDS["event"]
    state = "Cumple" if complies else "No cumple"

    deficient_zones = list(
        dict.fromkeys(
            section.zone_name or section.section_id
            for section in sorted(current.section_metrics, key=lambda s: s.event.bien_percentage)
            if section.event.bien_percentage < _COMPLIANCE_THRESHOLDS["event"]
        )
    )
    if deficient_zones:
        limited = deficient_zones[:5]
        if len(limited) == 1:
            zones_str = limited[0]
        else:
            zones_str = f"{', '.join(limited[:-1])} y {limited[-1]}"
        zones_part = f"; las principales zonas deficientes son {zones_str}."
    else:
        zones_part = "; todas las zonas evaluadas alcanzaron o superaron el umbral demostrativo."

    return (
        f"La precisión de eventos presenta estado {state} con "
        f"{metrics.bien} de {current.reviewed_rows} eventos correctos "
        f"({_percentage(metrics.bien_percentage)}){zones_part}"
    )


def _demographic_conclusion_text(current: CurrentAuditMetrics) -> str:
    id_threshold = _COMPLIANCE_THRESHOLDS["identity"]
    gen_threshold = _COMPLIANCE_THRESHOLDS["gender"]
    age_threshold = _COMPLIANCE_THRESHOLDS["age"]

    id_state = "Cumple" if current.identity_percentage >= id_threshold else "No cumple"
    gen_state = (
        "Cumple" if current.global_metrics.gender.bien_percentage >= gen_threshold else "No cumple"
    )
    age_state = (
        "cumple" if current.global_metrics.age.bien_percentage >= age_threshold else "no cumple"
    )

    if current.global_metrics.age.bien_percentage < age_threshold:
        deficient_zones = list(
            dict.fromkeys(
                section.zone_name or section.section_id
                for section in sorted(current.section_metrics, key=lambda s: s.age.bien_percentage)
                if section.age.bien_percentage < age_threshold
            )
        )
        limited = deficient_zones[:5]
        if len(limited) == 1:
            gap_str = limited[0]
        else:
            gap_str = f"{', '.join(limited[:-1])} y {limited[-1]}"
        age_suffix = f", con brechas especialmente marcadas en {gap_str}."
    else:
        other_deficient = list(
            dict.fromkeys(
                section.zone_name or section.section_id
                for section in sorted(
                    current.section_metrics,
                    key=lambda s: min(s.identity_percentage, s.gender.bien_percentage),
                )
                if (
                    section.identity_percentage < id_threshold
                    or section.gender.bien_percentage < gen_threshold
                )
            )
        )
        if other_deficient:
            limited = other_deficient[:5]
            if len(limited) == 1:
                gap_str = limited[0]
            else:
                gap_str = f"{', '.join(limited[:-1])} y {limited[-1]}"
            age_suffix = f"; las principales zonas con menor precisión son {gap_str}."
        else:
            age_suffix = (
                "; todas las zonas evaluadas alcanzaron o superaron el umbral demostrativo."
            )

    gen_bien = current.global_metrics.gender.bien
    gen_pct = _percentage(current.global_metrics.gender.bien_percentage)
    age_bien = current.global_metrics.age.bien
    age_pct = _percentage(current.global_metrics.age.bien_percentage)

    return (
        f"La cobertura Identity presenta estado {id_state} con "
        f"{current.identity_available} de {current.reviewed_rows} eventos "
        f"({_percentage(current.identity_percentage)}), y la precisión de género "
        f"presenta estado {gen_state} con {gen_bien} de "
        f"{current.reviewed_rows} eventos ({gen_pct}). "
        f"La precisión de edad {age_state} con {age_bien} de "
        f"{current.reviewed_rows} eventos ({age_pct})"
        f"{age_suffix}"
    )


def _section_presentation(section) -> dict[str, object]:
    return {
        "section_id": section.section_id,
        "zone_name": section.zone_name,
        "unit_label": section.zone_name or section.section_id,
        "reviewed_rows": section.reviewed_rows,
        "event_bien": section.event.bien,
        "event_percentage": _percentage(section.event.bien_percentage),
        "event_evaluation": _qualitative_evaluation(section.event.bien_percentage),
        "previous_audit": getattr(section, "previous_audit", "No aplica"),
        "gender_bien": section.gender.bien,
        "gender_percentage": _percentage(section.gender.bien_percentage),
        "age_bien": section.age.bien,
        "age_percentage": _percentage(section.age.bien_percentage),
        "identity_available": section.identity_available,
        "identity_percentage": _percentage(section.identity_percentage),
        "observation_summary": " · ".join(section.observation_notes) or "Sin observaciones",
    }


def _qualitative_evaluation(percentage: float) -> dict[str, str]:
    if percentage >= 98:
        return {"class_suffix": " excellent", "label": "Excelente"}
    if percentage >= 90:
        return {"class_suffix": " good", "label": "Bueno"}
    return {"class_suffix": " deficient", "label": "Deficiente"}


def _normalized_metadata(metadata: Mapping[str, str] | None) -> dict[str, str]:
    return normalize_reporting_metadata(metadata)


def _metadata_value(metadata: Mapping[str, str], aliases: tuple[str, ...]) -> str:
    return next(
        (metadata[_normalize(alias)] for alias in aliases if _normalize(alias) in metadata), PENDING
    )


def _declared_period(metadata: Mapping[str, str]) -> str:
    direct_period = _metadata_value(metadata, ("periodo",))
    if direct_period != PENDING:
        return direct_period
    period_parts = tuple(
        metadata[field] for field in _DECLARED_EVENT_PERIOD_FIELDS if field in metadata
    )
    return " · ".join(period_parts) if period_parts else PENDING


def _operator_metadata_rows(metadata: Mapping[str, str]) -> tuple[dict[str, str], ...]:
    fields = []
    if "cliente" in metadata:
        fields.append(("Cliente", metadata["cliente"]))
    fields.extend(
        [
            ("Tienda", metadata["tienda"]),
            ("Producto", metadata["producto"]),
            ("Fecha de asignación", metadata["fecha de asignacion"]),
        ]
    )
    if "cliente" not in metadata or metadata.get("auditor responsable") != metadata.get(
        "elaborado por"
    ):
        fields.append(("Auditor responsable", metadata["auditor responsable"]))
    fields.extend(
        [
            ("Elaborado por", metadata["elaborado por"]),
            ("Revisado por", "Pendiente"),
        ]
    )
    return tuple({"label": label, "value": value} for label, value in fields)


def _pending_information(
    report: CompletedAuditReportData, metadata: Mapping[str, str]
) -> tuple[str, ...]:
    supplied_aliases = set(metadata)
    pending = []
    for field in report.pending_metadata:
        normalized = _normalize(field)
        resolved = normalized in supplied_aliases
        if normalized == "elaborado por":
            resolved = (
                resolved
                or "auditor" in supplied_aliases
                or "auditor / elaborado por" in supplied_aliases
            )
        if not resolved:
            pending.append(field.capitalize())
    return tuple(pending)


def _percentage(value: float) -> str:
    return f"{value:.2f}%".replace(".", ",")


def _normalize(value: str) -> str:
    return normalize_metadata_key(value)


@dataclass(frozen=True, slots=True)
class VisualEvidenceItem:
    image_data_uri: str
    title: str
    timestamp: str
    description: str


def _parse_visual_evidence(supplied: Mapping[str, str]) -> tuple[VisualEvidenceItem, ...]:
    raw = (
        supplied.get("evidencia visual")
        or supplied.get("evidencia_visual")
        or supplied.get("visual_evidence")
        or supplied.get("evidencias")
    )
    if not raw:
        return ()
    data = None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return ()
    elif isinstance(raw, (list, tuple)):
        data = raw
    if not isinstance(data, (list, tuple)):
        return ()
    items: list[VisualEvidenceItem] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        img = (
            entry.get("image_data_uri")
            or entry.get("image_src")
            or entry.get("image")
            or entry.get("src")
            or ""
        )
        title = (
            entry.get("title")
            or entry.get("camera")
            or entry.get("zone")
            or entry.get("unit")
            or ""
        )
        timestamp = entry.get("timestamp") or entry.get("time") or entry.get("date") or ""
        desc = (
            entry.get("description")
            or entry.get("observation")
            or entry.get("obs")
            or entry.get("text")
            or ""
        )
        if img or title or desc:
            items.append(
                VisualEvidenceItem(
                    image_data_uri=str(img),
                    title=str(title),
                    timestamp=str(timestamp),
                    description=str(desc),
                )
            )
    return tuple(items)


def _evidence_grid_class(count: int) -> str:
    if count <= 6:
        return "evidence-grid--2col"
    if count <= 8:
        return "evidence-grid--2col-compact"
    return "evidence-grid--3col"
