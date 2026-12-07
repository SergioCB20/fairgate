"""Línea de comandos.

    python -m fairgate validate domains/davronov   # valida dataset.yaml y contratos (sin datos)
    python -m fairgate run domains/davronov        # ejecuta C1 → C2 → C3; exit 1 si bloquea
    python -m fairgate monitor domains/davronov    # Zona 3: C4 sobre lotes de producción; exit 1 = Trigger CT
    python -m fairgate export domains/davronov     # MLflow → RDF → SHACL (Zona 4)
    python -m fairgate query domains/davronov PC1  # pregunta de competencia sobre el grafo
    python -m fairgate query domains/davronov PC1 --historial  # sobre todo el repositorio RDF
    python -m fairgate report domains/davronov     # grafo + reporte de cumplimiento en PDF
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .data import PROJECT_ROOT, load_domain
from .engine import DataNotAvailable, Session
from .gates import check_contract, expected_cases


# --------------------------------------------------------------------------- colores
# Solo en una terminal interactiva; NO_COLOR desactiva y FAIRGATE_COLOR=1 fuerza (p. ej., al
# redirigir la salida). No cambia el contenido de los mensajes, solo su color.
_ANSI = {"ok": "32", "falla": "1;31", "warn": "1;33", "dim": "2", "cmd": "1;36"}


def _color_enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FAIRGATE_COLOR") == "1":
        return True
    return sys.stdout.isatty()


def _c(text: str, kind: str) -> str:
    return f"\033[{_ANSI[kind]}m{text}\033[0m" if _COLOR else text


_COLOR = False


def _c2_top_proxy(r) -> dict | None:
    """C2: variable que más separa los grupos por sí sola en el paso responsable (ya registrada en
    `details.by_step[*].top_proxies`; aquí solo se muestra)."""
    step = r.details.get("step")
    for s in r.details.get("by_step", []):
        if s.get("step") == step and s.get("top_proxies"):
            return s["top_proxies"][0]
    return None


def _print_result(res) -> None:
    status = "APRUEBA" if res.passed else "BLOQUEA"
    print("\n" + _c(f"== {res.contract_id} v{res.contract_version} · {res.subject} · {status}",
                    "ok" if res.passed else "falla"))
    for r in res.rules:
        if not r.applicable:
            print(_c(f"   {r.key}: no aplica ({r.details.get('reason', '')})", "dim"))
            continue
        mark = "ok " if r.passed else ("WARN" if r.severity == "warn" else "FALLA")
        kind = "ok" if r.passed else ("warn" if r.severity == "warn" else "falla")
        print(_c(f"   [{mark}] {r.message()}", kind))
        if not r.passed and "step" in r.details:
            print(_c(f"          paso responsable: {r.details['step']}", "warn"))
            top = _c2_top_proxy(r)
            if top:
                print(_c(f"          variable más asociada: {top['feature']} (AUC {top['auc']:.4f})", "warn"))


def main(argv: list[str] | None = None) -> int:
    global _COLOR
    _COLOR = _color_enabled()
    if _COLOR and os.name == "nt":
        os.system("")  # activa las secuencias ANSI en la consola de Windows
    os.environ.setdefault("MLFLOW_LOGGING_LEVEL", "WARNING")  # sin los mensajes INFO de MLflow
    logging.getLogger("mlflow").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="fairgate")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("validate", "run", "monitor", "export", "query", "report"):
        p = sub.add_parser(name)
        p.add_argument("domain")
        if name in ("run", "monitor"):
            p.add_argument("--no-lineage", action="store_true", help="no registrar en MLflow")
        if name == "monitor":
            p.add_argument("batches", nargs="*", help="CSV de lotes de producción; sin ellos, operación simulada")
            p.add_argument("--simulate", type=int, default=None,
                           help="número de lotes simulados a partir del conjunto de prueba (por defecto, el del C4)")
        if name == "query":
            p.add_argument("question", help="PC1..PC5 o MEDICIONES")
            p.add_argument("--historial", action="store_true",
                           help="consultar todas las ejecuciones del repositorio RDF, no solo la última")
        if name in ("export", "query", "report"):
            p.add_argument("--run-id", default=None, help="ejecución del pipeline en MLflow (por defecto, la última)")
    p = sub.add_parser("explain", help="reporte de scoring de un solicitante (art. 25.3, Reglamento Ley 31814)")
    p.add_argument("domain")
    p.add_argument("batch", help="CSV del lote de producción en que se evaluó la solicitud")
    p.add_argument("--fila", type=int, default=None, help="fila del lote, desde 1 (por defecto, el primer rechazado)")
    p.add_argument("--id", dest="pseudo_id", default=None, help="seudónimo del solicitante (requiere la clave configurada)")
    p.add_argument("--no-lineage", action="store_true", help="ejecutar el pipeline en memoria en vez de usar el registro")
    args = parser.parse_args(argv)

    domain = load_domain(args.domain)
    if args.cmd == "explain":
        return _explain(args, domain)
    if args.cmd in ("export", "query", "report"):
        return _semantic(args, domain)
    if args.cmd == "monitor":
        return _monitor(args, domain)
    if args.cmd == "validate":
        for c in domain.contracts_in_order():
            check_contract(c, domain.dataset)
            print(f"{c.contract_id} v{c.version} ({c.gate}): {len(expected_cases(c))} pruebas")
        print("Contratos válidos.")
        return 0

    try:
        session = Session(domain, log_lineage=False if args.no_lineage else None)
        outcomes = session.run()
    except DataNotAvailable as e:
        print(e, file=sys.stderr)
        return 2
    for out in outcomes:
        for res in out.results:
            _print_result(res)
    blocked = next((o for o in outcomes if not o.passed), None)
    if blocked:
        print("\n" + _c(f"Pipeline DETENIDO por {blocked.gate}.", "falla"))
        return 1
    print("\n" + _c("Pipeline aprobado.", "ok"))
    return 0


def _monitor(args, domain) -> int:
    """Zona 3. Con linaje, el modelo se carga del registro de MLflow (Trigger CD); sin linaje, se
    ejecuta el pipeline en memoria y se despliega el modelo que apruebe el C3."""
    from .monitoring import MonitorError, read_batch, simulate_batches

    try:
        monitor = _build_monitor(args, domain)
        if monitor is None:
            return 1
        if args.batches:
            batches = [read_batch(b, domain) for b in args.batches]
        else:
            from .data import load_batch, split

            k = args.simulate or int(monitor.contract.params.get("batches", 4))
            _, test = split(domain, load_batch(domain)[0])
            batches = simulate_batches(test, k, random_state=domain.dataset.split.random_state)
            print(f"Operación simulada: {k} lotes a partir del conjunto de prueba ({len(test)} registros).")
        outcomes = monitor.run(batches)
    except (MonitorError, DataNotAvailable) as e:
        print(e, file=sys.stderr)
        return 2
    for out in outcomes:
        _print_result(out.result)
        extra = out.result.extra
        if "rejections_explained" in extra:
            print(_c(f"   Razones de rechazo (SHAP): {extra['rejections_explained']} solicitantes rechazados explicados", "dim"))
        if extra["data_drift_alert"]:
            drifted = out.result.find(next(r.rule_id for r in out.result.rules if r.metric == "drift_share"), None)
            print(_c(f"   ALERTA de deriva de datos (warn): {', '.join(drifted.details['drifted'])}", "warn"))
        if extra["bias_drift_alert"]:
            print(_c("   ALERTA de deriva del sesgo: Trigger CT (reentrenamiento hacia la Zona 1)", "warn"))
    n_alerts = sum(o.result.extra["bias_drift_alert"] for o in outcomes)
    print(f"\n{len(outcomes)} lotes evaluados · {n_alerts} con deriva del sesgo.")
    if monitor.trigger_ct:
        print(_c("Trigger CT: reentrenar el modelo.", "warn"))
        return 1
    return 0


def _build_monitor(args, domain):
    """Modelo desplegado: del registro de MLflow (Trigger CD) o, sin linaje, del pipeline en memoria."""
    from .monitoring import Monitor

    if not args.no_lineage:
        return Monitor.from_registry(domain)
    session = Session(domain, log_lineage=False)
    blocked = next((o for o in session.run() if not o.passed), None)
    if blocked:
        print(f"Pipeline DETENIDO por {blocked.gate}: no hay modelo que desplegar.", file=sys.stderr)
        return None
    return Monitor.from_session(session, log_lineage=False)


def _explain(args, domain) -> int:
    """Reporte de scoring de un solicitante: puntaje, umbral, factores a favor y en contra y garantías."""
    from .applicant_report import ApplicantNotFound, explain_applicant, write_pdf
    from .monitoring import MonitorError, read_batch
    from .semantic.report import load_labels

    try:
        monitor = _build_monitor(args, domain)
        if monitor is None:
            return 1
        exp = explain_applicant(monitor, read_batch(args.batch, domain), row=args.fila, pseudo_id=args.pseudo_id)
    except (MonitorError, DataNotAvailable, ApplicantNotFound) as e:
        print(e, file=sys.stderr)
        return 2
    labels = load_labels(domain.path)
    name = lambda f: labels["variables"].get(f, f)  # noqa: E731
    verdict = _c("APROBADA", "ok") if exp.approved else _c("RECHAZADA", "falla")
    print(f"Solicitante {exp.pseudo_id} (fila {exp.row} de {exp.batch_id}): {verdict}")
    print(f"   Puntaje {exp.score:.2f} · punto de corte {exp.threshold:.2f}")
    for title, items in (("Bajaron el puntaje", exp.against), ("Subieron el puntaje", exp.in_favor)):
        if items:
            print(f"   {title}: " + ", ".join(f"{name(f.feature)} ({100 * f.weight:.0f} %)" for f in items))
    print(_c(f"   No se usaron: {', '.join(name(p) for p in exp.protected)}", "dim"))
    pdf = write_pdf(exp, PROJECT_ROOT / "reports" / f"solicitante-{exp.pseudo_id}.pdf", labels)
    print(f"Reporte del solicitante: {pdf}")
    return 0


def _print_rows(rows) -> None:
    """Una fila de resultado por bloque, un campo por línea."""
    for i, row in enumerate(rows, 1):
        items = list(row.items())
        for j, (k, v) in enumerate(items):
            lead = f"  [{i}] " if j == 0 else "      "
            print(lead + (_c(f"{k}=", "dim") + str(v) if _COLOR else f"{k}={v}"))


def _semantic(args, domain) -> int:
    from .semantic.export import LineageNotFound, export, validate
    from .semantic.queries import QUERIES, run_query
    from .semantic.report import add_report_node, load_labels, write_pdf
    from .semantic.store import Repository

    dataset = domain.dataset.name

    if args.cmd == "query" and args.historial:
        name = args.question.upper()
        if name not in QUERIES:
            print(f"Pregunta desconocida. Disponibles: {', '.join(QUERIES)}", file=sys.stderr)
            return 2
        repo = Repository(PROJECT_ROOT / "lineage")
        print(f"Repositorio RDF: {len(repo.runs(dataset))} ejecuciones de '{dataset}'")
        print(f"\n{name}: {QUERIES[name][0]}")
        rows = repo.query(name, dataset)
        _print_rows(rows)
        print(f"({len(rows)} resultados)")
        return 0

    try:
        run, graph, conforms, shacl_text, path = export(dataset, PROJECT_ROOT / "lineage", args.run_id)
    except LineageNotFound as e:
        print(e, file=sys.stderr)
        return 2
    print(f"Pipeline {run.run_id} · lote {run.batch_hash} · {len(run.gates)} ejecuciones de compuerta · "
          f"{len(graph)} tripletas")
    if not conforms:
        print("El grafo NO conforma las formas SHACL; no se incorpora al repositorio.\n" + shacl_text)
        return 1
    print(f"SHACL: conforma. Grafo: {path}")

    if args.cmd == "query":
        name = args.question.upper()
        if name not in QUERIES:
            print(f"Pregunta desconocida. Disponibles: {', '.join(QUERIES)}", file=sys.stderr)
            return 2
        print(f"\n{name}: {QUERIES[name][0]}")
        rows = run_query(graph, name)
        _print_rows(rows)
        print(f"({len(rows)} resultados)")
    elif args.cmd == "report":
        add_report_node(graph, run)
        conforms, shacl_text = validate(graph)
        if not conforms:
            print("El grafo con el reporte NO conforma las formas SHACL.\n" + shacl_text)
            return 1
        graph.serialize(path, format="turtle")
        pdf = write_pdf(graph, run, conforms, PROJECT_ROOT / "reports" / (Path(path).stem + ".pdf"),
                        labels=load_labels(domain.path))
        print(f"Reporte de cumplimiento: {pdf}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
