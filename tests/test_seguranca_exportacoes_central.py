"""Segurança da Central de Exportações: download respeita expiração e o perfil atual, pedidos do mesmo usuário são
serializados, conjuntos repetidos não multiplicam o trabalho e textos com espaços antes de = + - @ não viram fórmula."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth
from app.models.commercial_data import DataExportJob
from app.models.identity import LoginSession, Organization, User
from app.routers import data_exports as router_module
from app.services import data_exports as exports
from app.services.security import hash_secret

H = {"X-CSRF-Token": "csrf"}
BASE = "/api/v1/exportacoes"


@pytest.fixture
def env(tmp_path):
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (Organization.__table__, User.__table__, LoginSession.__table__, DataExportJob.__table__):
        table.create(engine)
    db = Session(engine, expire_on_commit=False)
    org = Organization(name="PRM"); db.add(org); db.flush()
    manager = User(organization_id=org.id, name="Gestor", email="g@prm.test", password_hash="x", role="gestor", active=True)
    seller = User(organization_id=org.id, name="Vendedor", email="v@prm.test", password_hash="x", role="vendedor", active=True)
    db.add_all([manager, seller]); db.commit()
    settings = Settings(_env_file=None, export_storage_dir=str(tmp_path / "exports"))
    yield SimpleNamespace(db=db, org=org, manager=manager, seller=seller, settings=settings)
    db.close(); engine.dispose()


def web(env, user):
    app = FastAPI(); app.include_router(router_module.router)
    auth = SimpleNamespace(user=user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_current_auth] = lambda: auth
    app.dependency_overrides[get_db_session] = lambda: env.db
    app.dependency_overrides[get_settings] = lambda: env.settings
    return TestClient(app)


def completed_job(env, user, *, expires_in=timedelta(hours=1), request=None):
    job = DataExportJob(organization_id=env.org.id, actor_id=user.id, status="completed", format="csv",
                        request=request or {"datasets": [{"key": "fornecedores", "fields": [], "filters": {}}], "all": False},
                        progress={}, audit={"downloads": []}, file_name="prm-fornecedores.csv",
                        expires_at=datetime.now(timezone.utc) + expires_in)
    env.db.add(job); env.db.commit()
    folder = exports.job_dir(env.settings, job)
    folder.mkdir(parents=True)
    (folder / job.file_name).write_text("id;nome\n1;Fornecedor\n", encoding="utf-8")
    return job, folder


def test_download_before_expiration_still_works(env):
    job, _ = completed_job(env, env.seller)
    response = web(env, env.seller).get(f"{BASE}/jobs/{job.id}/download")
    assert response.status_code == 200 and "Fornecedor" in response.text


def test_expired_download_is_gone_without_get_side_effects(env):
    # Um GET não apaga nem altera nada: a limpeza do vencido fica com a manutenção periódica.
    job, folder = completed_job(env, env.seller, expires_in=timedelta(minutes=-1))
    response = web(env, env.seller).get(f"{BASE}/jobs/{job.id}/download")
    assert response.status_code == 410
    assert folder.exists()
    env.db.refresh(job)
    assert job.status == "completed" and not (job.audit or {}).get("expired_at")
    assert web(env, env.seller).get(f"{BASE}/jobs/{job.id}/download").status_code == 410


def test_export_all_is_refused_after_manager_is_demoted(env):
    job, _ = completed_job(env, env.manager, request={"datasets": [{"key": "fornecedores", "fields": [], "filters": {}}], "all": True})
    assert web(env, env.manager).get(f"{BASE}/jobs/{job.id}/download").status_code == 200
    env.manager.role = "vendedor"; env.db.commit()
    response = web(env, env.manager).get(f"{BASE}/jobs/{job.id}/download")
    assert response.status_code == 403


def test_manager_only_dataset_is_refused_after_demotion(env):
    manager_only = next(d.key for d in exports.DATASETS.values() if d.manager_only)
    job, _ = completed_job(env, env.manager, request={"datasets": [{"key": manager_only, "fields": [], "filters": {}}], "all": False})
    env.manager.role = "vendedor"; env.db.commit()
    assert web(env, env.manager).get(f"{BASE}/jobs/{job.id}/download").status_code == 403


def test_job_creation_takes_the_per_user_lock_before_counting(env, monkeypatch):
    calls = []
    monkeypatch.setattr(router_module, "_serialize_user", lambda db, user_id: calls.append(user_id))
    monkeypatch.setattr(exports, "normalize_request", lambda db, user, body: {
        "datasets": [{"key": "fornecedores", "fields": [], "filters": {}}], "period": {}, "format": "csv", "zip_inner": "csv", "all": False})
    monkeypatch.setattr(exports, "estimate", lambda db, user, request: {"counts": {"fornecedores": 1}, "total": 1})
    monkeypatch.setattr(exports, "submit", lambda job_id, settings: None)
    client = web(env, env.seller)
    body = {"datasets": [{"key": "fornecedores"}], "format": "csv"}
    assert client.post(f"{BASE}/jobs", json=body, headers=H).status_code == 202
    assert client.post(f"{BASE}/jobs", json=body, headers=H).status_code == 202
    assert client.post(f"{BASE}/jobs", json=body, headers=H).status_code == 429     # limite padrão: 2 ativos
    assert calls == [env.seller.id] * 3
    assert env.db.scalar(select(func.count()).select_from(DataExportJob)) == 2


def test_lock_is_noop_on_sqlite_and_advisory_on_postgresql(env):
    router_module._serialize_user(env.db, env.seller.id)            # SQLite: nada a fazer, sem erro
    executed = []
    fake = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                           execute=lambda statement: executed.append(str(statement)))
    router_module._serialize_user(fake, uuid.uuid4())
    assert executed and "pg_advisory_xact_lock" in executed[0]


def test_repeated_dataset_keys_are_deduplicated(env, monkeypatch):
    monkeypatch.setattr(exports, "available", lambda db, user: [exports.DATASETS["fornecedores"]])
    request = exports.normalize_request(env.db, env.seller, {"datasets": [{"key": "fornecedores"}] * 20, "format": "xlsx"})
    assert [d["key"] for d in request["datasets"]] == ["fornecedores"]


@pytest.mark.parametrize("value", [" =1+1", "\t=HYPERLINK(\"x\")", "  +55 11", " -cmd", "   @SUM(A1)", "=1+1", "\r=x"])
def test_formula_like_text_is_neutralized_even_with_leading_spaces(value):
    assert exports.safe(value) == "'" + value


@pytest.mark.parametrize("value", ["Fornecedor", " texto", "a=b", ""])
def test_regular_text_is_kept(value):
    assert exports.safe(value) == value
