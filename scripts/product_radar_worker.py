"""Exclusive background consumer for Product Radar searches."""
import argparse
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_engine
from app.models.product_radar import RadarSearch
from app.services.radar_service import execute_search, fail_orphaned, now


def claim(session, settings=None):
    # Antes de pegar trabalho novo, libera pesquisas que ficaram "running" porque um worker anterior morreu.
    fail_orphaned(session, settings or get_settings())
    value = session.scalar(select(RadarSearch).where(RadarSearch.status == "queued")
        .order_by(RadarSearch.created_at).with_for_update(skip_locked=True).limit(1))
    if not value: return None
    if value.cancel_requested:
        value.status, value.finished_at = "cancelled", now(); session.commit(); return None
    value.status, value.started_at = "running", value.started_at or now(); session.commit()
    return value.id


def run(once=False):
    settings = get_settings()
    while True:
        with Session(get_engine()) as session:
            identifier = claim(session, settings)
        if identifier:
            with Session(get_engine()) as session: execute_search(session, identifier, settings)
        elif once: return
        else: time.sleep(settings.radar_worker_poll_seconds)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(); parser.add_argument("--once", action="store_true")
    run(parser.parse_args().once)
