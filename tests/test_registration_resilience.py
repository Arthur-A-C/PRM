"""Cadastro via API em lotes grandes: retentativas, falhas temporárias, campos protegidos, reinício e retomada.

Somente dublês: WooCommerce/WordPress simulados por httpx.MockTransport; nenhuma loja real é consultada ou alterada.
"""
import io
import json
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image
from registration_identity_fixture import mocked_registration_identity  # noqa: F401
from test_batch_publication import Shop, shade
from test_store_registration_zip import ORIGIN, SKU, Store, commercial, drain, jobs, package, settings  # noqa: F401

from app.services import store_protection as protection
from app.services import store_resilience as resilience
from app.services.store_publish import _protected_fields
from app.services.store_registration_jobs import Journal, failure_of, process_one
from app.services.store_registration_plan import upload_name

pytestmark = pytest.mark.usefixtures("mocked_registration_identity")

ALL = {"gallery": True, "documents": True, "main": True}


def tuned(jobs, **values):
    jobs.resilience = resilience.ResilienceSettings(_env_file=None, **values)
    return jobs


def item(jobs, identifier, sku=SKU):
    return next(i for i in jobs.detail(identifier, "org", "owner")["items"] if i["sku"] == sku)


def due(jobs):
    """Scheduled automatic retries become due now (instead of waiting the real backoff)."""
    with jobs.db() as db:
        db.execute("UPDATE jobs SET retry_at=0")


def approve_and_send(jobs, settings, transport_store, identifier, skus=None):
    jobs.approve(identifier, "org", "owner", skus)
    jobs.confirm(identifier, "org", "owner", settings, skus, confirmed=True)
    drain(jobs, settings, transport_store)


def preview(jobs, settings, store):
    identifier = jobs.create("choice", "org", "owner", None, package(), settings, identification="folder",
                             archive_name=SKU + ".zip")
    drain(jobs, settings, store)
    return identifier


class Faulty(Store):
    """Store double with scripted transient faults (timeouts, 429, 5xx) and PUT failures."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.script = []  # (predicate(request), outcome) consumed in order
        self.put_never_arrives = False
        self.requests = 0

    def handle(self, request):
        self.requests += 1
        for n, (predicate, outcome) in enumerate(self.script):
            if predicate(request):
                del self.script[n]
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        if request.method == "PUT" and self.put_never_arrives:
            raise httpx.ConnectError("conexão recusada", request=request)
        return super().handle(request)


def search(request):
    return request.method == "GET" and request.url.path.endswith("/products")


def timeout(request=None):
    return httpx.ReadTimeout("lenta", request=request)


# --- Leituras: timeout, 429 e 5xx com espera exponencial e Retry-After --------------------------------

def test_query_timeouts_are_retried_with_exponential_backoff(jobs, settings, _store_waits_are_recorded_not_slept):
    store = Faulty()
    store.script = [(search, timeout()), (search, timeout())]
    identifier = preview(tuned(jobs), settings, store)
    assert item(jobs, identifier)["state"] == "review"
    assert [w for w in _store_waits_are_recorded_not_slept if w >= 1] == [2.0, 4.0]


def test_http_429_respects_retry_after_and_503_is_retried(jobs, settings, _store_waits_are_recorded_not_slept):
    store = Faulty()
    store.script = [(search, httpx.Response(429, headers={"Retry-After": "7"}, json={})),
                    (search, httpx.Response(503, json={}))]
    identifier = preview(tuned(jobs), settings, store)
    assert item(jobs, identifier)["state"] == "review"
    assert [w for w in _store_waits_are_recorded_not_slept if w >= 1] == [7.0, 4.0]


def test_permanent_http_errors_are_not_retried(jobs, settings):
    store = Faulty()
    store.script = [(search, httpx.Response(401, json={}))]
    identifier = preview(tuned(jobs), settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "error" and current["failure"]["kind"] == "permanent" and current["attempts"] == 1


def test_timeout_beyond_retries_is_rescheduled_then_succeeds(jobs, settings):
    store = Faulty()
    store.script = [(search, timeout()) for _ in range(4)]  # 1 + 3 retries
    identifier = preview(tuned(jobs, auto_retries=2), settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "preview_queued" and current["attempts"] == 1 and current["retry_at"] > time.time()
    assert current["category"] == "erros_temporarios" and "nova tentativa automática 1/2" in current["error"]
    drain(jobs, settings, store)  # not due yet: nothing is claimed
    assert item(jobs, identifier)["state"] == "preview_queued"
    due(jobs); drain(jobs, settings, store)
    assert item(jobs, identifier)["state"] == "review"


def test_transient_failures_after_auto_retries_wait_for_explicit_retry(jobs, settings):
    store = Faulty()
    store.script = [(search, timeout()) for _ in range(4)]
    identifier = preview(tuned(jobs, auto_retries=0), settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "error" and current["category"] == "erros_temporarios"
    assert current["failure"] == {**current["failure"], "kind": "transient", "phase": "preview"}
    with pytest.raises(ValueError):
        jobs.retry_transient(identifier, "org", "owner")  # explicit confirmation required
    assert jobs.retry_transient(identifier, "org", "owner", confirmed=True) == [SKU]
    drain(jobs, settings, store)
    assert item(jobs, identifier)["state"] == "review"


def test_upload_503_retries_without_duplicating_media(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs, auto_retries=2), settings, store)
    store.fail_upload = {"prm-"}  # every upload answers 500 once
    approve_and_send(jobs, settings, store, identifier)
    current = item(jobs, identifier)
    assert current["state"] == "queued" and current["attempts"] == 1 and not store.puts
    store.fail_upload = set()
    due(jobs); drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "done" and len(store.puts) == 1
    assert len([u for i, u in store.library.items() if i > 10]) == 3  # one media per file, no duplicate


def test_send_phase_transient_after_auto_retries_requeues_same_approved_dry_run(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs, auto_retries=0), settings, store)
    approved = item(jobs, identifier)["dry_run"]["dry_run_sha256"]
    me = lambda r: r.url.path.endswith("/users/me")
    store.script = [(me, httpx.Response(503, json={})) for _ in range(4)]
    approve_and_send(jobs, settings, store, identifier)
    current = item(jobs, identifier)
    assert current["state"] == "error" and current["failure"]["phase"] == "publish" and store.posts == 0
    jobs.retry_transient(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "done" and current["dry_run"]["dry_run_sha256"] == approved


# --- Campos protegidos: alteração real x diferença de formato --------------------------------------------

def test_real_stock_change_blocks_explains_and_revalidation_recovers(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    before = commercial(store.product)
    jobs.approve(identifier, "org", "owner")
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    # Integração de estoque externa altera o produto entre a prévia e o envio.
    store.product.update(manage_stock=False, stock_quantity=None, stock_status="outofstock")
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "error" and current["category"] == "bloqueados_alteracao"
    assert set(current["failure"]["fields"]) == {"Gerenciar estoque", "Quantidade em estoque", "Situação do estoque"}
    assert current["failure"]["groups"] == ["Estoque"] and "outofstock" not in current["error"]  # names only, never values
    assert store.posts == 0 and not store.puts
    assert jobs.revalidate(identifier, "org", "owner", kind="protected_changed") == [SKU]
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "review" and current["approval"] is None
    assert "Estoque" in current["previous_divergence"]["text"]
    approve_and_send(jobs, settings, store, identifier)
    assert item(jobs, identifier)["state"] == "done"
    after = commercial(store.product)
    assert after == {**before, "stock_quantity": None, "stock_status": "outofstock", "manage_stock": False}


def test_real_price_change_is_never_ignored(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    store.product["regular_price"] = "209.90"
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["category"] == "bloqueados_alteracao" and current["failure"]["fields"] == ["Preço"] and not store.puts


def test_formatting_only_differences_do_not_block(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    store.product["regular_price"] = "199.9"  # was "199.90"
    store.product["description"] = store.product["description"] + "\r\n"
    store.product["meta_data"][0]["id"] = 2  # same metadata recreated with the same value
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "done" and len(store.puts) == 1
    events = [e for e in current["audit"] if e["event"] == "protected_format_only"]
    assert events and set(events[0]["detail"]["fields"]) == {"regular_price", "description", "meta:_yoast_wpseo_focuskw"}


def test_protection_diff_normalization():
    base = {"regular_price": "10.00", "sale_price": "", "stock_quantity": 3, "manage_stock": False,
            "categories": [{"id": 2, "name": "A &amp; B"}, {"id": 1, "name": "C"}], "description": "<p>a\r\nb</p>",
            "other_meta_data": [{"id": 1, "key": "x", "value": "5"}]}
    same = {"regular_price": "10", "sale_price": None, "stock_quantity": "3", "manage_stock": False,
            "categories": [{"id": 1, "name": "C"}, {"id": 2, "name": "A & B"}], "description": "<p>a\nb</p>",
            "other_meta_data": [{"id": 9, "key": "x", "value": "5.0"}]}
    assert protection.real(protection.diff(base, same)) == []
    changed = {**same, "stock_quantity": 0, "manage_stock": True, "other_meta_data": [{"id": 9, "key": "x", "value": "6"}]}
    assert {c["field"] for c in protection.real(protection.diff(base, changed))} == {"stock_quantity", "manage_stock", "meta:x"}
    assert protection.real(protection.diff(base, {**same, "stock_quantity": None}))  # null → 0/None is never "format"


def test_concurrent_change_during_upload_keeps_media_and_blocks(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    def touch(shop):
        if shop.posts == 3: shop.product["stock_quantity"] = 0
    store.on_get = touch
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["category"] == "bloqueados_alteracao" and "concorrente" in current["error"] and not store.puts
    store.on_get = None
    jobs.revalidate(identifier, "org", "owner"); drain(jobs, settings, store)
    approve_and_send(jobs, settings, store, identifier)
    assert item(jobs, identifier)["state"] == "done" and store.posts == 3  # media reused, not resent


# --- Reinício do worker, incerteza e retomada ------------------------------------------------------------

def test_worker_restart_during_preview_requeues_without_losing_the_item(jobs, settings):
    store = Faulty()
    tuned(jobs)
    identifier = jobs.create("choice", "org", "owner", None, package(), settings, identification="folder", archive_name=SKU + ".zip")
    assert jobs.claim()  # the worker died right after claiming
    with jobs.db() as db: db.execute("UPDATE jobs SET lease=0")
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "review" and any(e["event"] == "lease_expired" for e in current["audit"])


def test_worker_restart_during_send_reconciles_upload_by_library_identity(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    job = jobs.claim()
    with jobs.db() as db:
        plan = json.loads(db.execute("SELECT plan FROM jobs").fetchone()[0])
    first = plan["images"][0]
    # The POST reached the store, then the worker died before saving the answer.
    name = upload_name(first["name"], first["sha256"], first.get("role", "gallery"))
    store.next_id += 1; store.library[store.next_id] = ORIGIN + "/wp-content/uploads/2026/11/" + name
    store.titles[store.next_id] = Path(name).stem
    Journal(jobs, job["org"] + "|" + job["origin"] + "|" + SKU).put(first["sha256"], {"state": "sending", "at": time.time()})
    with jobs.db() as db: db.execute("UPDATE jobs SET lease=0")
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "uncertain" and current["category"] == "incertos" and store.posts == 0
    jobs.resume(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "done" and store.posts == 2  # the first file was found in the library, never resent
    assert any(e["event"] == "upload_reused" for e in current["audit"])


def test_put_that_never_arrived_is_resent_only_after_reading_the_store(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    store.put_never_arrives = True
    approve_and_send(jobs, settings, store, identifier)
    assert item(jobs, identifier)["state"] == "uncertain" and not store.puts
    store.put_never_arrives = False
    jobs.resume(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "done" and len(store.puts) == 1 and store.posts == 3
    assert any(e["event"] == "previous_put_not_applied" for e in current["audit"])


def test_applied_put_with_lost_readback_is_never_repeated(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    def blind(shop):
        if shop.puts: raise httpx.ReadTimeout("leitura perdida")
    store.on_get = blind
    approve_and_send(jobs, settings, store, identifier)
    assert item(jobs, identifier)["state"] == "uncertain" and len(store.puts) == 1
    store.on_get = None
    jobs.resume(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "done" and len(store.puts) == 1  # reconciled by reading, PUT not repeated


def test_pause_and_resume_batch(jobs, settings):
    store = Faulty()
    tuned(jobs)
    identifier = jobs.create("choice", "org", "owner", None, package(), settings, identification="folder", archive_name=SKU + ".zip")
    jobs.pause(identifier, "org", "owner")
    drain(jobs, settings, store)
    assert item(jobs, identifier)["state"] == "preview_queued" and jobs.detail(identifier, "org", "owner")["paused"]
    jobs.resume(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    assert item(jobs, identifier)["state"] == "review"


def test_done_products_are_never_requeued(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    approve_and_send(jobs, settings, store, identifier)
    with pytest.raises(ValueError):
        jobs.revalidate(identifier, "org", "owner")
    with pytest.raises(ValueError):
        jobs.retry_transient(identifier, "org", "owner", confirmed=True)
    jobs.resume(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    assert item(jobs, identifier)["state"] == "done" and len(store.puts) == 1 and store.posts == 3


def test_concurrency_limit_and_never_the_same_sku_twice(jobs, settings):
    tuned(jobs, concurrency=2)
    older = jobs.create("choice", "org", "owner", None, lot(["000301", "000302", "000303"]), settings, identification="folder",
                        archive_name="lote.zip", scope=ALL)
    newer = jobs.create("choice", "org", "owner", None, lot(["000301"]), settings, identification="folder",
                        archive_name="lote.zip", scope=ALL)
    first, second = jobs.claim(), jobs.claim()
    assert first and second and first["sku"] != second["sku"] and jobs.claim() is None  # limit 2
    assert first["batch"] == second["batch"] == older
    jobs.finish(first, "error", error="x"); jobs.finish(second, "error", error="x")
    third = jobs.claim()
    assert third["batch"] == older  # older batch first
    fourth = jobs.claim()
    if third["sku"] == "000301":
        assert fourth is None  # newer 000301 waits while the same SKU runs in the older batch
        jobs.finish(third, "error", error="x"); fourth = jobs.claim()
    assert (fourth["batch"], fourth["sku"]) == (newer, "000301")


def test_same_sku_in_two_batches_never_runs_twice(jobs, settings):
    tuned(jobs, concurrency=4)
    for _ in range(2):
        jobs.create("choice", "org", "owner", None, lot(["000401"]), settings, identification="folder",
                    archive_name="lote.zip", scope=ALL)
    assert jobs.claim() and jobs.claim() is None


def test_legacy_messages_are_classified():
    assert failure_of("error", "Campos protegidos alterados desde a prévia; nada enviado.", {})["kind"] == "protected_changed"
    assert failure_of("error", "Tempo limite excedido ao consultar a loja.", {})["kind"] == "transient"
    assert failure_of("uncertain", "Worker interrompido; reconciliar manualmente.", {})["kind"] == "uncertain"
    assert failure_of("error", "Permissões insuficientes para gravação: x. Nada enviado.", {})["kind"] == "permanent"


def test_legacy_blocked_item_finds_its_snapshot_by_hash(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    with jobs.db() as db:
        plan = json.loads(db.execute("SELECT plan FROM jobs").fetchone()[0])
        plan.pop("snapshot_ref")  # as stored by the version running in production
        db.execute("UPDATE jobs SET state='error',error='Campos protegidos alterados desde a prévia; nada enviado.',plan=?",
                   (json.dumps(plan),))
    store.product["stock_quantity"] = 0
    assert jobs.preview_product(identifier, SKU, plan)["stock_quantity"] == 7
    assert jobs.revalidate(identifier, "org", "owner", kind="protected_changed") == [SKU]
    drain(jobs, settings, store)
    assert "Quantidade em estoque" in item(jobs, identifier)["previous_divergence"]["fields"]


# --- Lote grande: 571 produtos e mais de 2.000 arquivos ----------------------------------------------------

def png(color, fmt="PNG"):
    stream = io.BytesIO(); Image.new("RGB", (8, 6), color).save(stream, fmt); return stream.getvalue()


def lot(skus):
    """Per SKU: <SKU>_1.png (principal), _2.jpg, _3.jpg (galeria), manual PDF and 3D ZIP — 5 files each."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for sku in skus:
            archive.writestr(f"{sku}/Fotos/{sku}_1.png", png(shade(sku)))
            archive.writestr(f"{sku}/Fotos/{sku}_2.jpg", png(shade(sku, 1), "JPEG"))
            archive.writestr(f"{sku}/Fotos/{sku}_3.jpg", png(shade(sku, 2), "JPEG"))
            archive.writestr(f"{sku}/{sku}_Manual.pdf", b"%PDF-1.4 manual " + sku.encode())
            inner = io.BytesIO()
            with zipfile.ZipFile(inner, "w") as model:
                model.writestr(zipfile.ZipInfo("modelo.step", date_time=(2020, 1, 1, 0, 0, 0)), "ISO-10303 " + sku)
            archive.writestr(f"{sku}/{sku}_Desenho 3D.zip", inner.getvalue())
    return stream.getvalue()


class BigShop(Shop):
    """Multi-product double with the same fault script as Faulty."""
    def __init__(self, skus):
        super().__init__(skus)
        self.script = []
        self.by_identifier = {p["id"]: p for p in self.products.values()}

    def by_id(self, identifier):
        return self.by_identifier[identifier]

    def handle(self, request):
        for n, (predicate, outcome) in enumerate(self.script):
            if predicate(request):
                del self.script[n]
                if isinstance(outcome, Exception): raise outcome
                return outcome
        if request.url.path.endswith("/system_status"):
            return httpx.Response(200, json={"environment": {"max_upload_size": 64 * 1024 * 1024}})
        return super().handle(request)


def everything_but_files(product):
    return {k: v for k, v in product.items() if k not in {"images", "meta_data"}} | {
        "other_meta": [m for m in product["meta_data"] if m["key"] != "_wcda_arquivos"]}


def run(jobs, settings, shop):
    transport = httpx.MockTransport(shop.handle)
    while process_one(jobs, settings, transport): pass


def test_571_products_with_2855_files_end_to_end(jobs, settings):
    tuned(jobs, auto_retries=0)
    skus = [f"{110000000000 + n:012d}" for n in range(571)]
    shop = BigShop(skus)
    before = {sku: everything_but_files(p) for sku, p in shop.products.items()}
    slow = set(skus[100:103])
    shop.script = [(lambda r, s=s: search(r) and r.url.params.get("sku") == s, timeout()) for s in slow for _ in range(4)]
    identifier = jobs.create("choice", "org", "owner", None, lot(skus), settings, identification="folder",
                             archive_name="lote.zip", scope=ALL)
    run(jobs, settings, shop)
    detail = jobs.detail(identifier, "org", "owner")
    assert detail["summary"]["counts"]["aguardando_aprovacao"] == 568 and detail["summary"]["counts"]["erros_temporarios"] == 3
    assert detail["summary"]["files_in_prm"] == 568 * 5 and detail["summary"]["files_published"] == 0
    jobs.approve(identifier, "org", "owner")
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    changed = skus[200:257]  # 57 products: stock synced by another system after the Dry Run
    for sku in changed:
        shop.products[sku].update(manage_stock=True, stock_quantity=0)
    run(jobs, settings, shop)
    summary = jobs.detail(identifier, "org", "owner")["summary"]
    assert summary["counts"]["enviados"] == 568 - 57 and summary["counts"]["bloqueados_alteracao"] == 57
    assert summary["counts"]["erros_temporarios"] == 3 and summary["files_published"] == (568 - 57) * 5
    assert len(shop.puts) == 568 - 57
    # Recovery without re-uploading the 1.2 GB: the batch files are still in the PRM.
    assert jobs.retry_transient(identifier, "org", "owner", confirmed=True) == sorted(slow, key=skus.index)
    assert len(jobs.revalidate(identifier, "org", "owner", kind="protected_changed")) == 57
    run(jobs, settings, shop)
    jobs.approve(identifier, "org", "owner")
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    run(jobs, settings, shop)
    detail = jobs.detail(identifier, "org", "owner")
    assert detail["summary"]["counts"]["enviados"] == 571 and detail["summary"]["progress_percent"] == 100.0
    assert len(shop.library) == 571 * 5 and shop.posts == 571 * 5 and len(shop.puts) == 571  # no duplicate media/PUT
    for sku in skus:
        expected = {**before[sku], **({"manage_stock": True, "stock_quantity": 0} if sku in changed else {})}
        assert everything_but_files(shop.products[sku]) == expected  # commercial data preserved (external stock kept)
    # Photo order _1 (principal), _2, _3 and document labels preserved.
    for current in detail["items"][:20]:
        names = {a["sha256"][:16]: a["name"] for a in current["dry_run"]["images"]["actions"]}
        order = [next(n for h, n in names.items() if h in shop.library[i["id"]]) for i in shop.products[current["sku"]]["images"]]
        assert order == [f"{current['sku']}_1.png", f"{current['sku']}_2.jpg", f"{current['sku']}_3.jpg"]
        labels = [d["label"] for d in next(m for m in shop.products[current["sku"]]["meta_data"] if m["key"] == "_wcda_arquivos")["value"]]
        assert len(labels) == 2


def test_protected_fields_helper_is_value_free():
    product = {"regular_price": "10.00", "stock_quantity": 3, "meta_data": []}
    changes = protection.diff(_protected_fields(product), _protected_fields({**product, "stock_quantity": 4}))
    assert changes == [{"field": "stock_quantity", "group": "Estoque", "label": "Quantidade em estoque", "kind": "real"}]
    error = protection.ProtectedFieldsChanged(changes)
    assert "4" not in str(error) and "3" not in str(error) and "Estoque (Quantidade em estoque)" in str(error)


def test_existing_queue_database_is_migrated_additively(tmp_path):
    """The production jobs.sqlite3 (previous schema) gains columns/tables; the batches schema stays rollback-safe."""
    import sqlite3
    from app.services.store_publish import PublishSettings
    from app.services.store_registration_jobs import Jobs
    folder = tmp_path / "queue"; folder.mkdir()
    with sqlite3.connect(folder / "jobs.sqlite3") as db:
        db.executescript("""CREATE TABLE batches(id TEXT PRIMARY KEY,org TEXT,owner TEXT,company TEXT,origin TEXT,created REAL);
            CREATE TABLE jobs(batch TEXT,sku TEXT,state TEXT,error TEXT DEFAULT '',plan TEXT DEFAULT '{}',token TEXT DEFAULT '',lease REAL DEFAULT 0,PRIMARY KEY(batch,sku));
            INSERT INTO batches VALUES('b1','org','owner','choice','https://staging.example.test',1);
            INSERT INTO jobs(batch,sku,state,error,plan) VALUES('b1','000123','error','Campos protegidos alterados desde a prévia; nada enviado.','{}');""")
    jobs = Jobs(PublishSettings(_env_file=None, storage_dir=str(folder)))
    with jobs.db() as db:
        assert [r[1] for r in db.execute("PRAGMA table_info(batches)")] == ["id", "org", "owner", "company", "origin", "created"]
        db.execute("INSERT INTO batches VALUES('b2','org','owner','choice','x',2)")  # previous version's INSERT still works
    current = jobs.detail("b1", "org", "owner")
    assert current["items"][0]["category"] == "bloqueados_alteracao" and current["summary"]["counts"]["bloqueados_alteracao"] == 1


# --- Trava PRM_PUBLISH_ENABLED: nada inesperado, nada recusado sem aviso ----------------------------------

def test_switch_off_refuses_queueing_with_clear_message_and_previews_still_work(jobs, settings, monkeypatch):
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", "false")
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)  # read-only preview works
    detail = jobs.detail(identifier, "org", "owner")
    assert detail["writes_enabled"] is False and "PRM_PUBLISH_ENABLED=false" in detail["writes_message"]
    jobs.approve(identifier, "org", "owner")  # approval writes nothing to the store
    with pytest.raises(ValueError, match="nada foi enfileirado"):
        jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    assert item(jobs, identifier)["state"] == "review" and store.posts == 0 and not store.puts


def test_switch_turned_off_after_queueing_waits_for_a_person_then_retries(jobs, settings, monkeypatch):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs, auto_retries=3), settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", "false")
    drain(jobs, settings, store)
    current = item(jobs, identifier)
    assert current["state"] == "error" and current["category"] == "erros_temporarios" and store.posts == 0  # no auto loop
    with pytest.raises(ValueError, match="PRM_PUBLISH_ENABLED"):
        jobs.retry_transient(identifier, "org", "owner", confirmed=True)
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", "true")
    jobs.retry_transient(identifier, "org", "owner", confirmed=True)
    drain(jobs, settings, store)
    assert item(jobs, identifier)["state"] == "done" and len(store.puts) == 1


def test_production_legacy_messages_of_this_batch_are_classified():
    for message in ("Falha ReadTimeout; confira configuração e arquivos.", "A loja recusou o upload (HTTP 520). Sem retry automático.",
                    "A loja recusou o upload (HTTP 524). Sem retry automático.", "Tempo limite excedido ao consultar a loja."):
        assert failure_of("error", message, {})["kind"] == "transient", message
    assert failure_of("error", "A loja recusou o upload (HTTP 413). Sem retry automático.", {})["kind"] == "permanent"


def test_options_timeout_during_permission_check_is_retried(jobs, settings):
    store = Faulty(wcda=[])
    identifier = preview(tuned(jobs), settings, store)
    store.script = [(lambda r: r.method == "OPTIONS", timeout()), (lambda r: r.method == "OPTIONS", timeout())]
    approve_and_send(jobs, settings, store, identifier)
    assert item(jobs, identifier)["state"] == "done"
