"""Reporte de scoring de un solicitante: explicación individual de una decisión de crédito.

Responde a la observación del jurado sobre el Reglamento de la Ley N.° 31814 (D.S. N.° 115-2025-PCM):
la evaluación crediticia es un uso de riesgo alto (art. 24.1, literal g), y cuando el sistema toma
decisiones que inciden en derechos, se debe explicar el resultado al usuario afectado con los
criterios y factores clave, en lenguaje accesible (art. 25.3). El personal debe poder revisar,
corregir o invalidar la decisión (art. 31.4).

El reporte se arma a partir del mismo scorer y del mismo explicador SHAP que usa la operación
(`monitoring.Monitor`), así que el puntaje, la decisión y los factores coinciden con lo que se
registró en el linaje. Tiene dos partes: la explicación para el solicitante y un bloque de control
para la entidad y el auditor, que la vincula con el modelo, el lote y el resultado del C4.

Los factores describen cómo se formó el puntaje, no causas (Cap. 6, 6.4). Este documento es
evidencia técnica; no certifica el cumplimiento legal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

import pandas as pd

from .explanations import contributions
from .monitoring import Monitor, ProductionBatch

MIN_WEIGHT = 0.01  # aporte mínimo para mostrar un factor
THRESHOLD = 0.5  # predict() de los clasificadores binarios de scikit-learn aprueba con probabilidad ≥ 0,5


@dataclass
class Factor:
    feature: str
    value: object
    contribution: float
    weight: float  # peso relativo dentro del solicitante (|contribución| / suma de |contribuciones|)


@dataclass
class ApplicantExplanation:
    dataset: str
    batch_id: str
    batch_hash: str
    batch_records: int
    row: int  # fila del lote, contada desde 1
    pseudo_id: str
    pseudonym_key: str
    score: float
    approved: bool
    against: list[Factor]
    in_favor: list[Factor]
    protected: list[str]
    lot_bias_drift: bool
    model_run_id: str | None
    pipeline_run_id: str | None
    training_hash: str
    contracts: dict[str, str] = field(default_factory=dict)
    threshold: float = THRESHOLD


class ApplicantNotFound(ValueError):
    pass


def explain_applicant(
    monitor: Monitor, batch: ProductionBatch, row: int | None = None, pseudo_id: str | None = None, top_k: int = 3
) -> ApplicantExplanation:
    """Puntúa el lote con el modelo desplegado, ejecuta el C4 y explica a un solicitante.

    El solicitante se elige por fila (desde 1) o por seudónimo; sin ninguno, el primer rechazado.
    No registra nada en MLflow: es una consulta sobre una decisión ya tomada.
    """
    monitor.log_lineage = False
    out = monitor.process(batch)
    scored = out.scored
    ids = list(scored.decisions.index)
    if pseudo_id is not None:
        if pseudo_id not in ids:
            raise ApplicantNotFound(f"No hay ningún solicitante con seudónimo {pseudo_id} en {batch.batch_id}.")
        pos = ids.index(pseudo_id)
    elif row is not None:
        if not 1 <= row <= len(ids):
            raise ApplicantNotFound(f"El lote {batch.batch_id} tiene {len(ids)} filas; la fila {row} no existe.")
        pos = row - 1
    else:
        rejected = [i for i, d in enumerate(scored.decisions["decision"]) if d == 0]
        if not rejected:
            raise ApplicantNotFound(f"Nadie fue rechazado en {batch.batch_id}; indique una fila.")
        pos = rejected[0]

    ds = monitor.domain.dataset
    features = ds.features.all
    x = batch.data[features].reset_index(drop=True).iloc[[pos]]
    x.index = [ids[pos]]
    contrib = contributions(monitor.model, x, monitor.reference[features], ds.favorable_label).iloc[0]
    total = float(contrib.abs().sum()) or 1.0
    raw = batch.data.reset_index(drop=True).iloc[pos]

    def factors(series: pd.Series) -> list[Factor]:
        # Se omiten los aportes de menos del 1 % del total: no movieron el puntaje.
        return [Factor(f, raw.get(f), float(v), abs(float(v)) / total) for f, v in series.items()
                if abs(float(v)) / total >= MIN_WEIGHT]

    contract = monitor.contract
    return ApplicantExplanation(
        dataset=ds.name,
        batch_id=batch.batch_id,
        batch_hash=batch.hash,
        batch_records=len(batch.data),
        row=pos + 1,
        pseudo_id=ids[pos],
        pseudonym_key=str(out.result.extra.get("pseudonym_key", "—")),
        score=float(scored.decisions["score"].iloc[pos]),
        approved=bool(scored.decisions["decision"].iloc[pos] == 1),
        against=factors(contrib[contrib < 0].sort_values()[:top_k]),
        in_favor=factors(contrib[contrib > 0].sort_values(ascending=False)[:top_k]),
        protected=[a.name for a in contract.protected_attributes],
        lot_bias_drift=bool(out.result.extra.get("bias_drift_alert", not out.result.passed)),
        model_run_id=monitor.model_run_id,
        pipeline_run_id=monitor.pipeline_run_id,
        training_hash=monitor.training_hash,
        contracts={c.contract_id: c.version for c in monitor.domain.contracts_in_order()},
    )


# ------------------------------------------------------------------------------------------- PDF


def _num(v, nd=2) -> str:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "—" if v is None else str(v)
    if n.is_integer() and nd <= 2 and abs(n) < 1e6:
        return f"{int(n)}".replace("-", "−")
    return f"{n:.{nd}f}".replace(".", ",").replace("-", "−")


def write_pdf(exp: ApplicantExplanation, path: Path, labels: dict | None = None) -> Path:
    from reportlab.graphics.shapes import Drawing, Rect, String
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from .semantic.report import COLOR_FAIL, COLOR_OK, GRID, HEADER, ZEBRA, _register_fonts

    font, bold, _ = _register_fonts()
    variables = (labels or {}).get("variables", {})

    def label(name):
        return variables.get(name, name)

    base = getSampleStyleSheet()["BodyText"]
    body = base.clone("cuerpo", fontName=font, fontSize=9.5, leading=13, spaceAfter=4)
    note = body.clone("nota", fontSize=7.5, leading=10, textColor=colors.HexColor("#444444"))
    cell = body.clone("celda", fontSize=8.5, leading=11, spaceAfter=0)
    head = cell.clone("encabezado", fontName=bold, textColor=colors.white)
    h0 = body.clone("titulo", fontName=bold, fontSize=16, leading=20, spaceAfter=2, textColor=colors.HexColor(HEADER))
    h1 = body.clone("seccion", fontName=bold, fontSize=11, leading=14, spaceBefore=9, spaceAfter=4,
                    textColor=colors.HexColor(HEADER))
    big = body.clone("grande", fontName=bold, fontSize=13, leading=17, spaceAfter=2)

    story: list = []
    P = lambda t, s=body: story.append(Paragraph(t, s))  # noqa: E731

    def table(header, rows, widths, style_extra=()):
        data = [[Paragraph(escape(str(c)), head) for c in header]]
        data += [[c if not isinstance(c, str) else Paragraph(c, cell) for c in r] for r in rows]
        t = Table(data, colWidths=[w * cm for w in widths], hAlign="LEFT")
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(HEADER)),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor(ZEBRA)]),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor(GRID)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            *style_extra,
        ]))
        story.append(t)
        story.append(Spacer(1, 0.15 * cm))

    def bar(weight, color, width=4.2 * cm):
        d = Drawing(width, 0.42 * cm)
        d.add(Rect(0, 0.08 * cm, width, 0.26 * cm, fillColor=colors.HexColor("#eef1f4"), strokeColor=None))
        d.add(Rect(0, 0.08 * cm, max(width * weight, 1), 0.26 * cm, fillColor=colors.HexColor(color), strokeColor=None))
        return d

    def factor_rows(items, color):
        return [[f"<b>{escape(label(f.feature))}</b>", escape(_num(f.value)), bar(f.weight, color),
                 f"{_num(100 * f.weight, 0)} %"] for f in items]

    # ----------------------------------------------------------------------------- encabezado
    P("Reporte de evaluación crediticia", h0)
    P(f"Solicitante <b>{escape(exp.pseudo_id)}</b> · lote {escape(exp.batch_id)} · "
      f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}", note)

    # ------------------------------------------------------------------------------- resultado
    tone = COLOR_OK if exp.approved else COLOR_FAIL
    verdict = "APROBADA" if exp.approved else "RECHAZADA"
    P(f'Su solicitud fue <font color="{tone}">{verdict}</font>.', big)
    P(f"Su <b>puntaje</b> fue <b>{_num(exp.score)}</b>, que es la probabilidad estimada de que pague el "
      f"crédito, en una escala de 0 a 1. Las solicitudes se aprueban con un puntaje de "
      f"<b>{_num(exp.threshold)}</b> o más.")
    d = Drawing(17.5 * cm, 0.9 * cm)
    w = 17.5 * cm
    d.add(Rect(0, 0.3 * cm, w, 0.3 * cm, fillColor=colors.HexColor("#eef1f4"), strokeColor=None))
    d.add(Rect(0, 0.3 * cm, w * min(max(exp.score, 0), 1), 0.3 * cm, fillColor=colors.HexColor(tone), strokeColor=None))
    d.add(Rect(w * exp.threshold - 0.6, 0.15 * cm, 1.2, 0.6 * cm, fillColor=colors.HexColor(HEADER), strokeColor=None))
    d.add(String(w * exp.threshold + 3, 0.68 * cm, f"punto de corte {_num(exp.threshold)}", fontName=font, fontSize=7))
    d.add(String(0, 0, "0", fontName=font, fontSize=7))
    d.add(String(w - 4, 0, "1", fontName=font, fontSize=7))
    story.append(d)

    # -------------------------------------------------------------------------------- factores
    P("¿Qué pesó en su resultado?", h1)
    P("Estas son las variables que más movieron su puntaje. El <b>peso</b> indica cuánto aportó cada una "
      "frente al total de su evaluación.", note)
    widths = [6.2, 3.0, 4.6, 2.0]
    if exp.against:
        P("<b>Lo que bajó su puntaje</b>")
        table(["Variable", "Su valor", "Peso", ""], factor_rows(exp.against, COLOR_FAIL), widths)
    if exp.in_favor:
        P("<b>Lo que subió su puntaje</b>")
        table(["Variable", "Su valor", "Peso", ""], factor_rows(exp.in_favor, COLOR_OK), widths)

    # ----------------------------------------------------------------------------- garantías
    P("¿Qué no se usó y qué controles pasó el modelo?", h1)
    names = [label(p).lower() for p in exp.protected]
    prot = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " y su " + names[-1]
    verb = "se usó" if len(names) == 1 else "se usaron"
    P(f"• Su <b>{escape(prot)}</b> no {verb} para calcular el puntaje: el modelo no los recibe.")
    P("• Antes de usarse, el modelo pasó controles de calidad y equidad: datos completos, que ninguna "
      "variable delate el sexo o la edad, y que no trate distinto a un grupo (contratos C1 a C3).")

    P("Sus derechos", h1)
    P("• Puede pedir que <b>una persona de la entidad revise esta decisión</b>. Esa persona puede confirmarla, "
      "corregirla o dejarla sin efecto.")
    P("• Puede pedir más información sobre los criterios de la evaluación a la entidad que la realizó.")

    # ------------------------------------------------------------------------------- control
    P("Datos de control (para la entidad y el auditor)", h1)
    c4 = (f'<font color="{COLOR_FAIL}"><b>Con deriva del sesgo</b></font>: la entidad recibió la alerta'
          if exp.lot_bias_drift else f'<font color="{COLOR_OK}"><b>Sin deriva del sesgo</b></font>')
    rows = [
        ["Seudónimo", f"{escape(exp.pseudo_id)} (clave {escape(exp.pseudonym_key)}) · fila {exp.row} del lote"],
        ["Lote evaluado", f"{escape(exp.batch_id)} · {exp.batch_records} registros · hash {escape(exp.batch_hash[:12])}"],
        ["Estado del lote en el C4", c4],
        ["Modelo (ejecución MLflow)", escape(str(exp.model_run_id or "en memoria, sin registro"))],
        ["Lote de entrenamiento", f"hash DVC {escape(str(exp.training_hash))}"],
        ["Contratos", escape(" · ".join(f"{k} v{v}" for k, v in exp.contracts.items()))],
        ["Marco legal", "Reglamento de la Ley N.° 31814 (D.S. N.° 115-2025-PCM): art. 24.1 g) riesgo alto; "
                        "art. 25.3 explicación al afectado; art. 31.4 supervisión humana"],
    ]
    table(["Dato", "Valor"], rows, [4.6, 12.9])
    P("<b>Cómo leer los factores.</b> Se calculan con SHAP: describen cuánto aportó cada variable al puntaje del "
      "modelo, no causas, y pueden cambiar con otro modelo. Este reporte es evidencia técnica de la decisión; "
      "no certifica el cumplimiento legal, que requiere una evaluación jurídica.", note)

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=1.8 * cm, rightMargin=1.8 * cm,
                            topMargin=1.4 * cm, bottomMargin=1.3 * cm,
                            title=f"Reporte de evaluación crediticia — {exp.pseudo_id}", lang="es")
    doc.build(story)
    return path


__all__ = ["ApplicantExplanation", "ApplicantNotFound", "Factor", "explain_applicant", "write_pdf"]
