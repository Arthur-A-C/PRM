"""Durable meeting worker. ASR is serialized by a PostgreSQL advisory lock.

The alerts stage also prepares the Pauta Semanal draft on the configured weekday/time (once per day).
"""
import argparse
import time
from sqlalchemy import inspect, text, select
from sqlalchemy.orm import Session
from app.config import get_settings
from app.db import get_engine
from app.models.meetings import Activity
from app.services.meeting_worker import process_next
from app.services.meeting_activities import sync_alerts


def weekly_agenda_drafts(engine, settings):
    """Never lets the agenda (GitHub/AI outage, missing migration) stop the alerts loop."""
    try:
        if inspect(engine).has_table("weekly_agendas"):
            from app.services.weekly_agenda import scheduled_drafts
            scheduled_drafts(engine, settings)
    except Exception as exc:
        print(f"Pauta semanal: {type(exc).__name__}", flush=True)


def supplier_followups(engine, settings):
    """Follow-up automático de fornecedores (regras em lote; idempotente). Falha aqui não para os alertas."""
    try:
        if inspect(engine).has_table("suppliers"):
            from app.services.supplier_followups import evaluate
            with Session(engine) as db, db.begin():
                stats = evaluate(db, settings=settings)
            if any(stats.values()):
                print(f"Follow-up de fornecedores: {stats}", flush=True)
    except Exception as exc:
        print(f"Follow-up de fornecedores: {type(exc).__name__}", flush=True)


def supplier_task_alerts(engine):
    """Avisos de tarefas internas de fornecedor vencidas (central de notificações). Falha aqui não para os alertas."""
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("activity_alerts")}
        if "supplier_task_id" in columns:
            from app.services.notifications import scan_supplier_tasks
            with Session(engine) as db, db.begin():
                scan_supplier_tasks(db)
    except Exception as exc:
        print(f"Avisos de tarefas de fornecedor: {type(exc).__name__}", flush=True)


_last_retention = 0.0
_last_proactive = 0.0


def intelligence_proactive(engine, settings):
    """Monitoramento proativo contínuo do PRM Intelligence + Outlook (padrão a cada 2 minutos)."""
    global _last_proactive
    if not (getattr(settings, "intelligence_enabled", False) and getattr(settings, "intelligence_proactive_enabled", True)):
        return
    interval = getattr(settings, "intelligence_proactive_interval_seconds", 120)
    if time.time() - _last_proactive < interval:
        return
    _last_proactive = time.time()
    try:
        if inspect(engine).has_table("intelligence_events"):
            from app.services.intelligence.proactive import run_cycle
            with Session(engine) as db:
                stats = run_cycle(db, settings, check_outlook=True)
            if stats.get("created"):
                print(f"PRM Intelligence, proativo: {stats}", flush=True)
    except Exception as exc:
        print(f"PRM Intelligence, proativo: {type(exc).__name__}", flush=True)


def intelligence_retention(engine, settings):
    """Retenção do PRM Intelligence, no máximo uma vez por hora. Falha aqui não para os alertas."""
    global _last_retention
    if time.time() - _last_retention < 3600:
        return
    _last_retention = time.time()
    try:
        if inspect(engine).has_table("intelligence_conversations"):
            from app.services.intelligence.retention import purge
            with Session(engine) as db:
                counts = purge(db, settings)
            if counts["conversas"]:
                print(f"PRM Intelligence, retenção: {counts}", flush=True)
    except Exception as exc:
        print(f"PRM Intelligence, retenção: {type(exc).__name__}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["analysis", "cards", "transcription", "alerts", "text"], default="text")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    engine, settings = get_engine(), get_settings()
    with engine.connect() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": 16102600 + ["analysis", "cards", "transcription", "alerts", "text"].index(args.stage)}):
            raise RuntimeError("Já existe worker desta fila")
        try:
            while True:
                if args.stage == "alerts":
                    with Session(engine) as db, db.begin():
                        for activity in db.scalars(select(Activity).where(Activity.approval == "published").with_for_update()).yield_per(100):
                            sync_alerts(db, activity)
                    supplier_followups(engine, settings)
                    supplier_task_alerts(engine)
                    weekly_agenda_drafts(engine, settings)
                    intelligence_proactive(engine, settings)
                    intelligence_retention(engine, settings)
                else:
                    for stage in (["analysis", "cards"] if args.stage == "text" else [args.stage]):
                        process_next(engine, settings, stage)
                if args.once:
                    break
                time.sleep(60 if args.stage == "alerts" else 2)
        finally:
            lock.execute(text("SELECT pg_advisory_unlock_all()"))


if __name__ == "__main__":
    main()
