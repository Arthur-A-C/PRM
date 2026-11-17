"""Remoção de arquivos em produção: ambientes, permissões, quatro olhos, backup, restauração e auditoria. Mocks only.

No test talks to a real store: every request goes to the Shop double through httpx.MockTransport.
"""
import io
import json
import sys
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).parent))
from test_store_file_removal import COMMERCIAL, Shop, commercial, jpeg  # noqa: E402

from app.models.identity import Organization, User
from app.models.store_operations import StoreOperationPermission
from app.services import removal_backup as backups
from app.services import store_file_removal as removal
from app.services import store_publish_grant as grants
from app.services import store_removal_production as production
from app.services.store_config import StoreSettings
from app.services.store_publish import PublishSettings
from app.services.store_registration_jobs import Jobs

ORIGINS = {"choice": "https://choicetech.com.br", "portwell": "https://portwell.com.br", "sag": "https://sagloja.devsplcomunic.com.br"}
PORTWELL_SKU, PORTWELL_PRODUCT, PORTWELL_MAIN = "315003005779", 18035, 18039


def docs_for(origin):
    return [{"label": "Datasheet", "url": origin + "/up/d.pdf", "filename": "d.pdf", "filesize": "90.8 KB"},
            {"label": "Desenho 3D", "url": origin + "/up/3d.zip", "filename": "3d.zip", "filesize": "2.84 MB"}]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(removal, "VERIFY_DELAYS", (0, 0))
    # A trava global fica ligada pelo tests/conftest.py (escritas vão para o Shop falso); os testes da trava a desligam.


@pytest.fixture
def switch(monkeypatch):
    monkeypatch.setenv(production.MASTER_SWITCH, "true")


@pytest.fixture
def settings():
    values = {"PRM_STORE_ORGANIZATION_ID": None}
    for company, origin in ORIGINS.items():
        prefix = company.upper()
        values.update({f"{prefix}_WC_URL": origin, f"{prefix}_WC_KEY": f"ck_{company}_secret", f"{prefix}_WC_SECRET": f"cs_{company}_secret",
                       f"{prefix}_WP_USER": f"user_{company}", f"{prefix}_WP_APP_PASSWORD": f"app_{company}_secret"})
    return values


@pytest.fixture
def people():
    """PostgreSQL stand-in (SQLite) with one organization and its users."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (Organization, User, StoreOperationPermission):
        model.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        org = Organization(name="Portwell Group"); other_org = Organization(name="Outra")
        db.add_all([org, other_org]); db.flush()
        users = {}
        for key, role, organization in [("dev", "desenvolvedor", org), ("ana", "gestor", org), ("bia", "gestor", org),
                                        ("caio", "gestor", org), ("vera", "vendedor", org), ("fora", "desenvolvedor", other_org)]:
            users[key] = User(name=key.title(), email=f"{key}@example.test", role=role, organization_id=organization.id,
                              password_hash="unused", active=True)
            db.add(users[key])
        db.flush()
        for company in ORIGINS:
            db.add(StoreOperationPermission(organization_id=org.id, user_id=users["dev"].id, company=company, can_admin=True,
                                            can_approve=True, can_execute=True, can_restore=True))
            db.add(StoreOperationPermission(organization_id=org.id, user_id=users["ana"].id, company=company, can_approve=True))
            db.add(StoreOperationPermission(organization_id=org.id, user_id=users["bia"].id, company=company, can_execute=True, can_restore=True))
        db.commit()
    yield SimpleNamespace(engine=engine, org=org, users=users, session=lambda: Session(engine, expire_on_commit=False))
    engine.dispose()


@pytest.fixture
def store_settings(settings, people):
    return StoreSettings(_env_file=None, **{**settings, "PRM_STORE_ORGANIZATION_ID": str(people.org.id)})


@pytest.fixture
def jobs(tmp_path):
    # Other publishers remain blocked; removal must work without using this policy.
    return Jobs(PublishSettings(_env_file=None, storage_dir=str(tmp_path / "q")))


def shops(products=None):
    return {company: Shop(products.get(company) if products else None, origin=origin) for company, origin in ORIGINS.items()} if products else None


def portwell_shop():
    origin = ORIGINS["portwell"]
    return Shop({PORTWELL_SKU: Shop.product(PORTWELL_PRODUCT, featured=PORTWELL_MAIN, gallery=[18040, 18041], docs=docs_for(origin))}, origin=origin)


class Flow:
    """One store, one batch, the real queue and worker, users from the PostgreSQL stand-in."""

    def __init__(self, jobs, settings, people, shop, company, mode, skus):
        self.jobs, self.settings, self.people, self.shop, self.company = jobs, settings, people, shop, company
        self.org = str(people.org.id)
        self.removals = removal.Removals(jobs)
        self.envs = production.Environments(jobs)
        self.batch = self.removals.create(company, self.org, self.uid("ana"), mode, list(skus), settings)
        self.drain()

    def uid(self, key):
        return str(self.people.users[key].id)

    def companies(self, key):
        with self.people.session() as db:
            perms = production.summary(db, self.people.users[key])
        return [c for c, p in perms.items() if any(p.values())]

    def drain(self):
        while removal.process_one(self.jobs, self.settings, httpx.MockTransport(self.shop.handle), session_factory=self.people.session):
            pass

    def enable(self):
        self.envs.set_production(self.org, self.company, True, self.uid("dev"), preflight={"ok": True, "checks": []})

    def approve(self, key="ana", skus=None):
        return self.removals.approve(self.batch, self.org, self.uid(key), skus, companies=self.companies(key))

    def execute(self, key="bia", skus=None, drain=True):
        with self.people.session() as db:
            queued = self.removals.confirm(self.batch, self.org, self.uid(key), self.settings, skus, companies=self.companies(key), confirmed=True, authorization_session=db)
        if drain: self.drain()
        return queued

    def restore(self, key="bia", skus=None, drain=True):
        with self.people.session() as db:
            queued = self.removals.request_restore(self.batch, self.org, self.uid(key), skus, companies=self.companies(key), confirmed=True, authorization_session=db)
        if drain: self.drain()
        return queued

    def view(self, key="ana"):
        return self.removals.detail(self.batch, self.org, self.uid(key), self.companies(key))

    def item(self, sku=None):
        items = self.view()["items"]
        return next(i for i in items if sku is None or i["sku"] == sku)

    def events(self, sku=None):
        with self.jobs.db() as db:
            return [r["event"] for r in db.execute("SELECT event FROM audit WHERE batch=? AND (? IS NULL OR sku=?) ORDER BY at", (self.batch, sku, sku))]

    def grant_states(self):
        return [g["state"] for g in grants.listing(self.jobs)]


def portwell(jobs, settings, people, mode="main"):
    return Flow(jobs, settings, people, portwell_shop(), "portwell", mode, [PORTWELL_SKU])


# --- Homologação preservada e trava mestra ------------------------------------------------------

def test_role_flow_needs_no_environment_policy_or_grants(jobs, store_settings, people, monkeypatch):
    def forbidden(*args, **kwargs): pytest.fail("Legacy gate called")
    monkeypatch.setattr(PublishSettings, "authorize", forbidden)
    for name in ("find", "issue_removal", "consume"):
        monkeypatch.setattr(grants, name, forbidden)
    with people.session() as db:
        db.query(StoreOperationPermission).delete(); db.commit()
    flow = portwell(jobs, store_settings, people)
    flow.approve("ana"); flow.execute("ana"); flow.restore("ana")
    assert flow.item()["state"] == "restored" and flow.grant_states() == []
    assert production.master_switch()  # a trava global precisa estar ligada para gravar (store_write_gate)
    assert flow.item()["restore"]["verified"]


def test_environment_switch_blocks_role_execution_before_any_write(jobs, store_settings, people, monkeypatch):
    """Antes a trava era ignorada; agora PRM_REMOVAL_PRODUCTION_ALLOWED=false impede qualquer gravação na loja."""
    flow = portwell(jobs, store_settings, people)
    monkeypatch.setenv(production.MASTER_SWITCH, "false")
    flow.approve("dev"); flow.execute("dev")
    assert flow.item()["state"] != "done"
    assert not flow.shop.writes


def test_old_queued_operation_requires_fresh_confirmation(jobs, store_settings, people):
    flow = portwell(jobs, store_settings, people)
    flow.approve()
    with jobs.db() as db:
        db.execute("UPDATE removal_items SET state='queued' WHERE batch=?", (flow.batch,))
    flow.drain()
    assert flow.item()["state"] == "blocked" and "Confirmação" in flow.item()["error"]
    assert not flow.shop.writes


def test_enabling_production_requires_successful_preflight(jobs, store_settings, people, switch):
    envs = production.Environments(jobs)
    with pytest.raises(ValueError, match="Teste de conexão"):
        envs.set_production(str(people.org.id), "sag", True, "dev", preflight={"ok": False, "checks": []})
    assert not envs.get(str(people.org.id), "sag")["production"]


# --- Fluxo completo: caso real da Portwell -----------------------------------------------------

def test_portwell_main_image_removal_with_backup_and_restore(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="main")
    before = commercial(flow.shop, PORTWELL_SKU)
    dry = flow.item()["dry_run"]
    assert dry["product_id"] == PORTWELL_PRODUCT and dry["unlink"]["images"][0]["id"] == PORTWELL_MAIN
    assert dry["writes"] == [{"api": "wordpress", "method": "POST", "endpoint": f"product/{PORTWELL_PRODUCT}", "payload": {"featured_media": 0}}]
    flow.enable(); flow.approve("ana")
    flow.execute("bia")
    item = flow.item()
    p = flow.shop.products[PORTWELL_SKU]
    assert item["state"] == "done" and item["result"]["verified"]
    assert (p["featured"], p["gallery"]) == (0, [18040, 18041]) and commercial(flow.shop, PORTWELL_SKU) == before
    assert item["backup"]["images"] == 1 and item["backup"]["verified"]
    manifest = backups.verify(backups.folder(jobs, flow.org, "portwell", PORTWELL_SKU, dry["dry_run_sha256"]))
    assert manifest["media"][0]["media_id"] == PORTWELL_MAIN and manifest["media"][0]["status"] == "present"
    assert manifest["before"]["main"] == PORTWELL_MAIN and manifest["files"] == [] and not manifest["physical_copy"]
    assert flow.grant_states() == []
    assert {"approved", "queued", "role_authorized", "backup_verified", "role_verified", "removal_sent", "removal_verified", "done"} <= set(flow.events(PORTWELL_SKU))
    assert item["approval"]["by"] == flow.uid("ana") and item["execution"] == {**item["execution"], "by": flow.uid("bia"), "env": "production"}
    flow.restore("bia")
    assert flow.item()["state"] == "restored"
    assert (p["featured"], p["gallery"]) == (PORTWELL_MAIN, [18040, 18041]) and commercial(flow.shop, PORTWELL_SKU) == before
    assert flow.grant_states() == [] and "DELETE" not in flow.shop.methods


# --- Quatro olhos e permissões (API e worker) --------------------------------------------------

def test_developer_self_approval_execute_restore_is_audited(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve("dev")
    # Operational autonomy does not depend on per-store rows or terminal SKU grants.
    with people.session() as db:
        db.query(StoreOperationPermission).filter_by(user_id=people.users["dev"].id).delete()
        db.commit()
    flow.execute("dev")
    assert flow.item()["state"] == "done" and flow.item()["backup"]["verified"]
    flow.restore("dev")
    assert flow.item()["state"] == "restored"
    with jobs.db() as db:
        events = [json.loads(r["detail"]) for r in db.execute("SELECT detail FROM audit WHERE event='role_authorized'")]
    assert {e["action"] for e in events} == {"execute", "restore"}
    assert all(e["policy"] == "role-v1" and e["self_approved"] for e in events)
    assert "role_verified" in flow.events()


def test_manager_self_executes_and_restores_without_permission_rows(jobs, store_settings, people):
    with people.session() as db:
        db.query(StoreOperationPermission).delete(); db.commit()
    flow = portwell(jobs, store_settings, people)
    flow.approve("ana"); flow.execute("ana"); flow.restore("ana")
    assert flow.item()["state"] == "restored"
    assert not flow.view()["environment"]["four_eyes"]
    assert "role_authorized" in flow.events()


def test_worker_rechecks_role_after_confirmation(jobs, store_settings, people):
    flow = portwell(jobs, store_settings, people)
    flow.approve(); flow.execute("bia", drain=False)
    with people.session() as db:
        db.get(User, people.users["bia"].id).role = "vendedor"; db.commit()
    flow.drain()
    assert flow.item()["state"] == "blocked" and "cargo" in flow.item()["error"] and not flow.shop.writes


def test_worker_rechecks_deactivated_user(jobs, store_settings, people):
    flow = portwell(jobs, store_settings, people)
    flow.approve(); flow.execute("bia", drain=False)
    with people.session() as db:
        db.get(User, people.users["bia"].id).active = False; db.commit()
    flow.drain()
    assert flow.item()["state"] == "blocked" and not flow.shop.writes


def test_a_legacy_grant_cannot_replace_confirmation(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve("dev")
    with jobs.db() as db:
        db.execute("BEGIN IMMEDIATE")
        grants.issue_removal(jobs, batch=flow.batch, sku=PORTWELL_SKU, minutes=30, actor=flow.uid("dev"),
                             env="production", approver=flow.uid("dev"), db=db)
        db.execute("UPDATE removal_items SET state='queued' WHERE batch=?", (flow.batch,))
    flow.drain()
    assert flow.item()["state"] == "blocked" and "Confirmação" in flow.item()["error"] and not flow.shop.writes


def test_production_grants_are_short_and_removal_only(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve()
    with pytest.raises(ValueError, match="1 a 30"):
        grants.issue_removal(jobs, batch=flow.batch, sku=PORTWELL_SKU, minutes=31, actor=flow.uid("bia"), env="production")
    assert not grants.production_allowed(jobs.db().__enter__(), flow.org, "portwell", "publish")
    grant = {"env": "production", "purpose": "publish", "company": "portwell", "origin": ORIGINS["portwell"], "sku": PORTWELL_SKU, "product_id": PORTWELL_PRODUCT}
    with pytest.raises(ValueError, match="não corresponde"):
        grants.check(grant, company="portwell", origin=ORIGINS["portwell"], sku=PORTWELL_SKU)


def test_permission_rules(people):
    with people.session() as db:
        db.query(StoreOperationPermission).delete(); db.commit()
        for name in ("dev", "ana", "bia", "caio"):
            for company in ORIGINS:
                assert all(production.permissions_for(db, people.users[name], company).values())
        assert not any(production.permissions_for(db, people.users["vera"], "sag").values())
        assert not production.user_may(db, people.users["fora"].id, people.org.id, "sag", "admin")
        db.get(User, people.users["bia"].id).active = False; db.commit()
        assert not production.user_may(db, people.users["bia"].id, people.org.id, "sag", "execute")


# --- Registro da remoção (sem cópia física) ---------------------------------------------------------

def downloads(shop):
    """Records every request for a media file (/up/...): the removal record must never download files."""
    seen, handle = [], shop.handle
    def tracking(request):
        if request.url.path.startswith("/up/"): seen.append(request.url.path)
        return handle(request)
    shop.handle = tracking
    return seen


@pytest.mark.parametrize("damage", ["missing", "corrupt", "media_record", "old_host"])
def test_broken_or_missing_files_never_block_the_removal(jobs, store_settings, people, switch, damage):
    if damage == "old_host":  # WCDA links still pointing to a previous domain of the store (404 there)
        docs = [{**e, "url": e["url"].replace(ORIGINS["portwell"], "https://portwellloja.devsplcomunic.com.br")} for e in docs_for(ORIGINS["portwell"])]
        shop = Shop({PORTWELL_SKU: Shop.product(PORTWELL_PRODUCT, featured=PORTWELL_MAIN, gallery=[18040, 18041], docs=docs)}, origin=ORIGINS["portwell"])
        flow = Flow(jobs, store_settings, people, shop, "portwell", "all", [PORTWELL_SKU])
    else:
        flow = portwell(jobs, store_settings, people, mode="all")
    flow.enable(); flow.approve()
    seen = downloads(flow.shop)
    if damage == "missing": flow.shop.missing_files.add("d.pdf")
    if damage == "corrupt": flow.shop.corrupt_files.add("3d.zip")
    if damage == "media_record": flow.shop.deleted_media.add(18040)
    flow.execute()
    item = flow.item()
    p = flow.shop.products[PORTWELL_SKU]
    assert item["state"] == "done" and item["result"]["verified"] and seen == []
    assert (p["featured"], p["gallery"]) == (0, []) and "DELETE" not in flow.shop.methods
    manifest = backups.verify(backups.folder(jobs, flow.org, "portwell", PORTWELL_SKU, item["dry_run"]["dry_run_sha256"]))
    assert manifest["before"]["gallery"] == [18040, 18041] and len(manifest["documents"]) == 2
    if damage == "media_record":
        assert next(m for m in manifest["media"] if m["media_id"] == 18040)["status"] == "missing"
    assert not list(backups.root(jobs).rglob("*.partial"))


def test_record_detects_tampering_on_disk(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="documents")
    flow.enable(); flow.approve(); flow.execute()
    path = backups.folder(jobs, flow.org, "portwell", PORTWELL_SKU, flow.item()["dry_run"]["dry_run_sha256"])
    (path / "manifest.json").write_bytes((path / "manifest.json").read_bytes().replace(b"Datasheet", b"Alterado"))
    with pytest.raises(backups.BackupError, match="Manifesto"):
        backups.verify(path)
    flow.restore()
    assert flow.item()["state"] == "restore_error" and "Manifesto" in flow.item()["error"]


def test_unwritable_record_still_blocks_the_removal(jobs, store_settings, people, switch, monkeypatch):
    flow = portwell(jobs, store_settings, people, mode="all")
    flow.enable(); flow.approve()
    def disk_full(*args, **kwargs): raise OSError("disco cheio")
    monkeypatch.setattr(backups, "_write_atomic", disk_full)
    flow.execute()
    assert flow.item()["state"] in {"blocked", "error"} and not flow.shop.writes


def test_restore_relinks_only_media_still_in_the_library(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="all")
    before = commercial(flow.shop, PORTWELL_SKU)
    flow.enable(); flow.approve(); flow.execute()
    flow.shop.deleted_media.update({PORTWELL_MAIN, 18041})
    flow.restore()
    item = flow.item()
    p = flow.shop.products[PORTWELL_SKU]
    assert item["state"] == "restored" and sorted(item["restore"]["missing_media"]) == sorted([18041, PORTWELL_MAIN])
    assert p["gallery"] == [18040] and p["featured"] in {0, 18040} and not flow.shop.uploads  # nothing re-uploaded
    assert "media_missing" in flow.events(PORTWELL_SKU) and commercial(flow.shop, PORTWELL_SKU) == before
    assert not [w for w in flow.shop.writes if w[0] == "wp/v2/media"] and "DELETE" not in flow.shop.methods


def test_restore_puts_documents_back_exactly_even_if_a_file_is_gone(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="documents")
    flow.enable(); flow.approve(); flow.execute()
    flow.shop.missing_files.add("d.pdf")
    flow.restore()
    value = next(m for m in flow.shop.products[PORTWELL_SKU]["meta_data"] if m["key"] == "_wcda_arquivos")["value"]
    assert flow.item()["state"] == "restored" and value == docs_for(ORIGINS["portwell"]) and not flow.shop.uploads


def test_restore_rechecks_active_role_after_queue(jobs, store_settings, people):
    flow = portwell(jobs, store_settings, people)
    flow.approve(); flow.execute()
    flow.restore("bia", drain=False)
    writes = len(flow.shop.writes)
    with people.session() as db:
        db.get(User, people.users["bia"].id).role = "vendedor"; db.commit()
    flow.drain()
    assert flow.item()["state"] == "restore_error" and "cargo" in flow.item()["error"]
    assert len(flow.shop.writes) == writes


# --- Verificação e reconferência ----------------------------------------------------------------

def test_stale_read_back_is_never_done_and_reconcile_settles_it(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="main")
    flow.enable(); flow.approve()
    original = flow.shop.handle
    flow.shop.handle = lambda request: httpx.Response(200, json={}) if request.method == "POST" and "/wp/v2/product/" in request.url.path else original(request)
    flow.execute()
    assert flow.item()["state"] == "uncertain" and "não confirmada" in flow.item()["error"]
    flow.removals.request_reconcile(flow.batch, flow.org, flow.uid("ana"), companies=flow.companies("ana"))
    flow.drain()
    assert flow.item()["state"] == "review" and flow.item()["approval"] is None  # store unchanged: approve again
    flow.shop.handle = original
    flow.approve(); flow.execute()
    assert flow.item()["state"] == "done"


def test_reconcile_confirms_a_write_that_landed_late(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="main")
    flow.enable(); flow.approve()
    original, late = flow.shop.handle, []
    def handle(request):
        if request.method == "POST" and "/wp/v2/product/" in request.url.path:
            late.append(request); return httpx.Response(200, json={})
        return original(request)
    flow.shop.handle = handle
    flow.execute()
    assert flow.item()["state"] == "uncertain"
    original(late[0])  # the store applies it later (cache/queue)
    flow.removals.request_reconcile(flow.batch, flow.org, flow.uid("bia"), companies=flow.companies("bia"))
    flow.drain()
    assert flow.item()["state"] == "done" and flow.item()["result"]["reconciled"]


def test_reprocess_never_replans_an_item_that_may_have_been_written(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="main")
    flow.enable(); flow.approve()
    flow.shop.fail_on = lambda path, payload: True
    flow.shop.handle_original = flow.shop.handle
    flow.execute()
    assert flow.item()["state"] == "error"  # explicit 500, verified unchanged: safe to plan again
    assert flow.removals.reprocess(flow.batch, flow.org, flow.uid("ana"), companies=flow.companies("ana")) == 1


# --- Concorrência, duplicidade e rede -----------------------------------------------------------

def test_product_changed_between_dry_run_and_execution(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people, mode="gallery")
    flow.enable(); flow.approve()
    flow.shop.products[PORTWELL_SKU]["gallery"].append(18050)
    flow.execute()
    assert flow.item()["state"] == "error" and "concorrente" in flow.item()["error"] and not flow.shop.writes
    assert flow.grant_states() == []


def test_duplicate_execution_is_refused(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve()
    flow.execute("bia", drain=False)
    with pytest.raises(ValueError, match="Nenhum item aprovado"):
        flow.execute("bia", drain=False)
    flow.drain()
    writes = len(flow.shop.writes)
    with pytest.raises(ValueError):
        flow.execute("bia")
    assert grants.listing(jobs) == [] and len(flow.shop.writes) == writes == 1


def test_pause_returns_to_review_without_grants(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve()
    flow.execute("bia", drain=False)
    flow.removals.pause(flow.batch, flow.org, flow.uid("bia"), companies=flow.companies("bia"))
    assert flow.grant_states() == [] and flow.item()["state"] == "review"


@pytest.mark.parametrize("failure", ["connect", "timeout_after_write"])
def test_network_failures(jobs, store_settings, people, switch, failure):
    flow = portwell(jobs, store_settings, people, mode="main")
    flow.enable(); flow.approve()
    original = flow.shop.handle
    def handle(request):
        if request.method == "POST" and "/wp/v2/product/" in request.url.path:
            if failure == "connect": raise httpx.ConnectError("rede", request=request)
            original(request); raise httpx.ReadTimeout("resposta perdida", request=request)
        return original(request)
    flow.shop.handle = handle
    flow.execute()
    item = flow.item()
    if failure == "connect":
        # Unknown outcome is decided by the read-back: nothing changed, so it is never "done".
        assert item["state"] == "uncertain" and flow.shop.products[PORTWELL_SKU]["featured"] == PORTWELL_MAIN
    else:
        assert item["state"] == "done" and flow.shop.products[PORTWELL_SKU]["featured"] == 0


def test_invalid_credentials_fail_preflight_and_execution(jobs, store_settings, people, switch):
    shop = portwell_shop()
    original = shop.handle
    shop.handle = lambda request: httpx.Response(401, json={"code": "rest_not_logged_in"}) if request.url.path.endswith("/users/me") else original(request)
    result = production.preflight(store_settings, "portwell", transport=httpx.MockTransport(shop.handle))
    assert not result["ok"] and any("401" in c["detail"] for c in result["checks"])
    assert "app_portwell_secret" not in json.dumps(result) and "ck_portwell_secret" not in json.dumps(result)
    flow = Flow(jobs, store_settings, people, shop, "portwell", "main", [PORTWELL_SKU])
    flow.enable(); flow.approve(); flow.execute()
    assert flow.item()["state"] == "error" and not shop.writes


# --- Diferenças entre lojas ----------------------------------------------------------------------

@pytest.mark.parametrize("company,shape", [
    ("choice", {"featured": 11, "gallery": [12, 13], "docs": True}),
    ("portwell", {"featured": 18039, "gallery": [18040], "docs": True}),
    ("sag", {"featured": 0, "gallery": [31, 32], "docs": False}),  # SAG: gallery without main, no WCDA meta
])
def test_three_stores_remove_all_and_restore(jobs, store_settings, people, switch, company, shape):
    origin = ORIGINS[company]
    product = Shop.product(500, featured=shape["featured"], gallery=shape["gallery"], docs=docs_for(origin), meta=shape["docs"])
    shop = Shop({"000777": product}, origin=origin)
    before = commercial(shop, "000777")
    flow = Flow(jobs, store_settings, people, shop, company, "all", ["000777"])
    dry = flow.item()["dry_run"]
    assert ("Produto sem metadado" in " ".join(dry["warnings"])) == (not shape["docs"])
    flow.enable(); flow.approve(); flow.execute()
    item = flow.item()
    p = shop.products["000777"]
    assert item["state"] == "done" and (p["featured"], p["gallery"]) == (0, [])
    assert item["backup"]["documents"] == (2 if shape["docs"] else 0) and commercial(shop, "000777") == before
    assert backups.folder(jobs, flow.org, company, "000777", dry["dry_run_sha256"]).is_dir()
    flow.restore()
    assert flow.item()["state"] == "restored" and (p["featured"], p["gallery"]) == (shape["featured"], shape["gallery"])


def test_environments_are_independent_per_store(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable()
    assert flow.envs.get(flow.org, "portwell")["active"] and not flow.envs.get(flow.org, "choice")["active"]
    assert not flow.envs.get("outra-org", "portwell")["active"]


# --- API -----------------------------------------------------------------------------------------

@pytest.fixture
def api(jobs, store_settings, people, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.dependencies import get_current_auth
    from app.db import get_db_session
    from app.routers import store_file_removal as router, store_integrations
    from app.services.security import hash_secret
    app = FastAPI(); app.include_router(router.router)
    state = SimpleNamespace(user=people.users["ana"])
    shop = portwell_shop()
    session = people.session()
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=state.user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_db_session] = lambda: session
    monkeypatch.setattr(store_integrations, "StoreSettings", lambda: store_settings)
    monkeypatch.setattr(router, "Jobs", lambda: jobs)
    monkeypatch.setattr(router, "preflight_transport", httpx.MockTransport(shop.handle))
    secure = TestClient(app, base_url="https://prm.local")
    plain = TestClient(app, base_url="http://prm.local")
    drain = lambda: [None for _ in iter(lambda: removal.process_one(jobs, store_settings, httpx.MockTransport(shop.handle), session_factory=people.session), False)]
    yield SimpleNamespace(https=secure, http=plain, state=state, users=people.users, shop=shop, drain=drain, jobs=jobs)
    session.close()


H = {"X-CSRF-Token": "csrf"}


def blocked_attempts(jobs):
    with jobs.db() as db:
        return [json.loads(r["detail"]) for r in db.execute("SELECT detail FROM audit WHERE event='blocked_attempt' ORDER BY at")]


def test_api_full_production_flow_over_https(api):
    c, u = api.https, api.users
    api.state.user = u["ana"]
    envs = c.get("/api/v1/remocao-arquivos/ambientes").json()
    assert envs["authorization"] == "role-v1" and all(e["active"] and not e["four_eyes"] for e in envs["companies"])
    batch = c.post("/api/v1/remocao-arquivos", data={"empresa": "portwell", "modo": "main", "skus": PORTWELL_SKU}, headers=H).json()["id"]
    api.drain(); url = f"/api/v1/remocao-arquivos/{batch}"
    assert c.post(url + "/aprovar", json={}, headers=H).status_code == 200
    assert c.post(url + "/executar", json={"confirmacao": "EXECUTAR 2 PORTWELL"}, headers=H).status_code == 422
    assert c.post(url + "/executar", json={"confirmacao": "EXECUTAR 1 PORTWELL"}, headers=H).status_code == 200
    api.drain()
    assert c.get(url).json()["items"][0]["state"] == "done"
    backup = c.get(url + f"/backup/{PORTWELL_SKU}")
    with zipfile.ZipFile(io.BytesIO(backup.content)) as archive: assert "manifest.json" in archive.namelist()
    report = c.get(url + "/relatorio").content.decode("utf-8-sig")
    assert "Ana" in report and "production" in report
    assert c.post(url + "/restaurar", json={"confirmacao": "RESTAURAR 1 PORTWELL"}, headers=H).status_code == 200
    api.drain()
    assert c.get(url).json()["items"][0]["state"] == "restored"
    audit = c.get(url + "/auditoria").json()["items"]
    assert {"approved", "role_authorized", "backup_verified", "removal_verified", "restore_done", "blocked_attempt"} <= {a["event"] for a in audit}
    assert "secret" not in json.dumps(audit)


def test_api_developer_owns_full_flow_without_manual_grant(api, switch):
    c = api.https
    api.state.user = api.users["dev"]
    batch = c.post("/api/v1/remocao-arquivos", data={"empresa": "portwell", "modo": "main", "skus": PORTWELL_SKU}, headers=H).json()["id"]
    url = f"/api/v1/remocao-arquivos/{batch}"
    api.drain()
    assert c.post(url + "/executar", json={"confirmacao": "EXECUTAR 1 PORTWELL"}, headers=H).status_code == 422
    assert c.post(url + "/aprovar", json={}, headers=H).status_code == 200
    assert c.post(url + "/executar", json={}, headers=H).status_code == 422
    assert c.post(url + "/executar", json={"confirmacao": "EXECUTAR 1 PORTWELL"}).status_code == 403
    assert c.post(url + "/executar", json={"confirmacao": "EXECUTAR 1 PORTWELL"}, headers=H).status_code == 200
    api.drain()
    item = c.get(url).json()["items"][0]
    assert item["state"] == "done" and item["backup"]["verified"] and item["result"]["verified"]
    assert c.post(url + "/restaurar", json={}, headers=H).status_code == 422
    assert c.post(url + "/restaurar", json={"confirmacao": "RESTAURAR 1 PORTWELL"}, headers=H).status_code == 200
    api.drain()
    assert c.get(url).json()["items"][0]["state"] == "restored"
    audit = c.get(url + "/auditoria").json()["items"]
    assert {"execute", "restore"} == {e["detail"]["action"] for e in audit if e["event"] == "role_authorized"}
    api.state.user = api.users["vera"]
    for action in ("aprovar", "executar", "restaurar"):
        assert c.post(url + "/" + action, json={}, headers=H).status_code == 403


@pytest.mark.parametrize("change", ["inactive", "other_org", "vendedor"])
def test_developer_restore_rechecks_current_identity(jobs, store_settings, people, switch, change):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve("dev"); flow.execute("dev")
    flow.restore("dev", drain=False)
    writes = len(flow.shop.writes)
    with people.session() as db:
        user = db.get(User, people.users["dev"].id)
        if change == "inactive": user.active = False
        elif change == "other_org": user.organization_id = people.users["fora"].organization_id
        else: user.role = "vendedor"
        db.commit()
    flow.drain()
    assert flow.item()["state"] == "restore_error"
    assert len(flow.shop.writes) == writes


def test_worker_rejects_revoked_approver(jobs, store_settings, people, switch):
    flow = portwell(jobs, store_settings, people)
    flow.enable(); flow.approve(); flow.execute(drain=False)
    with people.session() as db:
        db.get(User, people.users["ana"].id).role = "vendedor"
        db.commit()
    flow.drain()
    assert flow.item()["state"] == "blocked" and not flow.shop.writes
    assert "Aprovação" in flow.item()["error"]


def test_confirmation_and_csrf_are_required_without_environment_switch(api):
    c = api.http
    api.state.user = api.users["caio"]  # gestor without any store permission row
    batch = c.post("/api/v1/remocao-arquivos", data={"empresa": "portwell", "modo": "main", "skus": PORTWELL_SKU}, headers=H).json()["id"]
    api.drain(); url = f"/api/v1/remocao-arquivos/{batch}"
    assert c.post(url + "/aprovar", json={}).status_code == 403
    assert c.post(url + "/aprovar", json={}, headers=H).status_code == 200
    assert c.post(url + "/executar", json={}, headers=H).status_code == 422
    assert c.post(url + "/executar", json={"confirmacao": "EXECUTAR 1 PORTWELL"}, headers=H).status_code == 200
    api.drain()
    assert c.get(url).json()["items"][0]["state"] == "done"


def test_api_legacy_configuration_is_retired_without_mutation(api):
    c = api.https
    for user in ("ana", "dev"):
        api.state.user = api.users[user]
        listing = c.get("/api/v1/remocao-arquivos/permissoes").json()
        assert set(listing["admin_of"]) == set(ORIGINS)
        for endpoint in ("producao", "quatro-olhos"):
            assert c.post("/api/v1/remocao-arquivos/ambientes/sag/" + endpoint, json={"ativar": True}, headers=H).status_code == 410
        change = {"usuario": str(api.users["caio"].id), "empresa": "sag"}
        assert c.put("/api/v1/remocao-arquivos/permissoes", json=change, headers=H).status_code == 410
    with api.jobs.db() as db:
        assert db.execute("SELECT COUNT(*) FROM removal_environments").fetchone()[0] == 0


def test_api_visibility_between_users_and_organizations(api):
    c, u = api.https, api.users
    api.state.user = u["caio"]  # no store permission
    batch = c.post("/api/v1/remocao-arquivos", data={"empresa": "portwell", "modo": "main", "skus": PORTWELL_SKU}, headers=H).json()["id"]
    api.state.user = u["bia"]
    assert c.get(f"/api/v1/remocao-arquivos/{batch}").status_code == 200  # store permission
    api.state.user = u["fora"]
    assert c.get(f"/api/v1/remocao-arquivos/{batch}").status_code in {403, 404}
    api.state.user = u["vera"]
    assert c.get(f"/api/v1/remocao-arquivos/{batch}").status_code == 403


# --- Página, migração e bootstrap ---------------------------------------------------------------

def test_page_has_production_controls():
    from test_operations_workspace import Elements, render
    html = render("Remoção de Arquivos")
    ids = [a["id"] for _, a in Elements(html).nodes if "id" in a]
    assert len(ids) == len(set(ids))
    assert {"rm-environments", "rm-env-grid", "rm-confirm", "rm-confirm-phrase", "rm-confirm-input",
            "rm-audit", "rm-audit-toggle", "rm-batch-env"} <= set(ids)
    actions = [a.get("data-action") for _, a in Elements(html).nodes if a.get("data-action")]
    assert {"aprovar", "executar", "restaurar", "reconferir", "pausar", "cancelar", "reprocessar"} <= set(actions)
    assert "store_removal_restore.py" not in html  # restoring no longer needs the terminal


def test_migration_adds_only_the_permission_table():
    import importlib.util
    path = Path(__file__).parents[1] / "migrations/versions/20261022_0012_store_operation_permissions.py"
    spec = importlib.util.spec_from_file_location("m0012", path); module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    assert module.down_revision == "20261021_0011" and [t.name for t in module.STORE_OPERATION_TABLES] == ["store_operation_permissions"]


def test_bootstrap_cli_grants_admin_only_to_developers(people, jobs):
    import importlib.util
    path = Path(__file__).parents[1] / "scripts/removal_permissions.py"
    spec = importlib.util.spec_from_file_location("removal_permissions", path); cli = importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)
    with people.session() as db:
        with pytest.raises(SystemExit, match="desenvolvedor"):
            cli.grant_admin(db, "ana@example.test", ["sag"], "cli:test", jobs)
        user = cli.grant_admin(db, "caio@example.test".replace("caio", "dev"), ["sag"], "cli:test", jobs)
        assert production.permissions_for(db, user, "sag")["admin"]
    with jobs.db() as db:
        assert db.execute("SELECT event FROM audit WHERE batch='permissoes:sag'").fetchone()["event"] == "permission_bootstrap"
    assert not production.Environments(jobs).get(str(people.org.id), "sag")["production"]  # bootstrap never enables production
