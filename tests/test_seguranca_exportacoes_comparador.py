"""Segurança do comparador de catálogos: CSV com teto de linhas, leitura em lotes com a sessão aberta durante o envio,
limite de downloads simultâneos por usuário e relatório sem caminho do servidor."""
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db import get_db_session
from app.dependencies import get_current_auth, require_module_access
from app.routers import catalog_comparison as router_module
from app.services.catalog_comparison import pipeline
from app.services.security import hash_secret
from tests.test_catalog_comparison import client, cmp_db, persist, sources  # noqa: F401  (fixtures)

BASE = "/api/v1/comparador-catalogos"


@pytest.fixture(autouse=True)
def clean_slots():
    router_module._EXPORT_SLOTS.clear()
    yield
    router_module._EXPORT_SLOTS.clear()


@pytest.fixture
def published(sources, cmp_db):
    run, _ = persist(cmp_db.db, cmp_db.org.id, pipeline.analyze(sources, log=lambda *_: None))
    return run


def test_export_above_row_cap_is_refused_before_streaming(published, cmp_db, monkeypatch):
    seller = client(cmp_db, cmp_db.seller)
    monkeypatch.setenv("PRM_COMPARISON_EXPORT_MAX_ROWS", "3")
    response = seller.get(BASE + "/export.csv", params={"tipo": "cobertura"})
    assert response.status_code == 422 and "limite de 3" in response.json()["detail"]
    assert not router_module._EXPORT_SLOTS                     # recusa antes de ocupar vaga
    monkeypatch.setenv("PRM_COMPARISON_EXPORT_MAX_ROWS", "1000")
    ok = seller.get(BASE + "/export.csv", params={"tipo": "cobertura"})
    assert ok.status_code == 200
    assert len([line for line in ok.text.splitlines() if line.strip()]) == 1 + 9   # cabeçalho + 9 registros


def test_every_export_type_still_streams(published, cmp_db):
    manager = client(cmp_db, cmp_db.manager)
    for tipo in ("pares", "cobertura", "ofertas", "pendencias"):
        response = manager.get(BASE + "/export.csv", params={"tipo": tipo})
        assert response.status_code == 200, (tipo, response.text)
        assert response.text.startswith("﻿analysis_run_id;filtros;versoes;")
        assert response.headers["cache-control"] == "no-store"
    assert not router_module._EXPORT_SLOTS                     # vagas devolvidas ao fim do envio


def test_database_session_stays_open_while_rows_are_streamed(published, cmp_db):
    """A consulta roda dentro do gerador: a dependência com yield só pode fechar a sessão depois do envio."""
    state = {"closed": False, "queries_while_open": 0}

    class GuardedSession(Session):
        def execute(self, *args, **kwargs):
            assert not state["closed"], "sessão fechada antes do fim do streaming"
            state["queries_while_open"] += 1
            return super().execute(*args, **kwargs)

    def session_dependency():
        session = GuardedSession(cmp_db.db.get_bind())
        try:
            yield session
        finally:
            state["closed"] = True
            session.close()

    app = FastAPI(); app.include_router(router_module.router, dependencies=[Depends(require_module_access)])
    auth = SimpleNamespace(user=cmp_db.seller, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_current_auth] = lambda: auth
    app.dependency_overrides[get_db_session] = session_dependency
    response = TestClient(app).get(BASE + "/export.csv", params={"tipo": "pares"})
    assert response.status_code == 200, response.text
    assert state["closed"] and state["queries_while_open"] >= 1      # a consulta em lotes rodou com a sessão aberta


def test_concurrent_exports_per_user_are_limited(published, cmp_db):
    first = router_module._acquire_export(cmp_db.seller.id)
    second = router_module._acquire_export(cmp_db.seller.id)
    with pytest.raises(HTTPException) as blocked:
        router_module._acquire_export(cmp_db.seller.id)
    assert blocked.value.status_code == 429
    assert client(cmp_db, cmp_db.seller).get(BASE + "/export.csv", params={"tipo": "cobertura"}).status_code == 429
    other_user = router_module._acquire_export(cmp_db.manager.id)    # o limite é por usuário
    first()
    assert client(cmp_db, cmp_db.seller).get(BASE + "/export.csv", params={"tipo": "cobertura"}).status_code == 200
    second(); other_user()
    assert not router_module._EXPORT_SLOTS


def test_forgotten_slot_expires(cmp_db, monkeypatch):
    router_module._acquire_export(cmp_db.seller.id)
    router_module._acquire_export(cmp_db.seller.id)
    monkeypatch.setattr(router_module, "EXPORT_SLOT_SECONDS", 0)
    router_module._acquire_export(cmp_db.seller.id)()            # vagas vencidas não bloqueiam


def test_invalid_row_cap_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("PRM_COMPARISON_EXPORT_MAX_ROWS", "muitas")
    assert router_module.export_max_rows() == 200_000
    monkeypatch.delenv("PRM_COMPARISON_EXPORT_MAX_ROWS")
    assert router_module.export_max_rows() == 200_000


def test_overview_never_exposes_server_report_path(published, cmp_db):
    published.report_path = "/srv/prm/data/comparador/execucao-1/relatorio.md"
    cmp_db.db.commit()
    seller = client(cmp_db, cmp_db.seller).get(BASE + "/overview")
    manager = client(cmp_db, cmp_db.manager).get(BASE + "/overview")
    assert seller.json()["run"]["relatorio"] is None
    assert manager.json()["run"]["relatorio"] == "relatorio.md"
    assert "/srv/prm" not in seller.text and "/srv/prm" not in manager.text


def test_family_bar_sources_are_escaped_in_frontend():
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "app/static/js/catalog-comparison.js").read_text(encoding="utf-8")
    assert "`${esc(k)} ${fmt(v)}`" in script and "`${k} ${fmt(v)}`" not in script
