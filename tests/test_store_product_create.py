"""Cadastro via API com a opção "Produto novo": pasta do SKU com produto.txt + descricao.html + fotos -> Dry Run
(só leitura) -> aprovação -> criação PUBLICADA numa única chamada -> desfazer (lixeira)."""
import io
import json
import re
import zipfile
from copy import deepcopy

import httpx
import pytest
from PIL import Image
from registration_identity_fixture import mocked_registration_identity  # noqa: F401

from app.services.store_config import StoreSettings
from app.services.store_product_create import parse_price, parse_sheet, sanitize_description
from app.services.store_publish import PublishSettings
from app.services.store_registration_jobs import Jobs, process_one

pytestmark = pytest.mark.usefixtures("mocked_registration_identity")

SKU = "FT-2405"
ORIGIN = "https://staging.example.test"
SHEET = """Título: Fonte Chaveada 24V 5A
Categoria: Fontes > Fontes Chaveadas
Descrição curta: Fonte para trilho DIN.
Saída protegida contra curto.
Marca: Trelin
Atributo Tensão: 24 V
Atributo Corrente: 5 A
Preço: R$ 1.159,90
"""
DESCRIPTION = """<html><head><title>x</title></head><body><h2 class="t">Fonte</h2><p style="color:red">Saída 24 V
<a href="https://trelin.cn/x" target="_blank">site</a></p><table><tr><td colspan="2">ok</td></tr></table>
<font>texto</font></body></html>"""


ANIMATED = """<!doctype html><html><head><title>demo</title><style>@keyframes gira{to{transform:rotate(1turn)}}
.pw{animation:gira 2s infinite}</style><script src="https://cdn.example.net/anim.js"></script></head>
<body><div class="pw" onclick="go()">Como funciona</div>
<script>let a = 1, b = 2, go = true; if (a < b && go) { console.log("ok"); }</script></body></html>"""


def jpeg(color="red"):
    stream = io.BytesIO(); Image.new("RGB", (20, 20), color).save(stream, "JPEG"); return stream.getvalue()


def package(sheet=SHEET, description=DESCRIPTION, images=("_1", "_2"), extra=None):
    files = {f"{SKU}/produto.txt": sheet.encode("utf-8"), f"{SKU}/{SKU}_Datasheet.pdf": b"%PDF-1.4 gerado"}
    if description is not None:
        files[f"{SKU}/descricao.html"] = description.encode("utf-8")
    for n, suffix in enumerate(images):
        files[f"{SKU}/{SKU}{suffix}.jpg"] = jpeg(["red", "blue", "green"][n % 3])
    files.update(extra or {})
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for path, content in files.items(): archive.writestr(path, content)
    return stream.getvalue()


class Store:
    """WooCommerce + mídia do WordPress; criação (POST products) e lixeira (DELETE) só chegam aqui."""
    def __init__(self):
        self.product, self.library, self.titles, self.next_id = None, {}, {}, 100
        self.created, self.deleted, self.methods, self.updates = [], [], [], []
        self.categories = [{"id": 5, "name": "Fontes", "parent": 0}, {"id": 6, "name": "Fontes Chaveadas", "parent": 5}]
        self.attributes = [{"id": 3, "name": "Tensão"}]
        self.capabilities = {c: True for c in ("upload_files", "edit_products", "publish_products", "edit_published_products",
                                               "edit_others_products", "delete_products", "delete_published_products")}
        self.lose_create = self.strip_code = False

    def handle(self, request):
        path, method = request.url.path, request.method
        self.methods.append((method, path))
        if method == "OPTIONS":
            return httpx.Response(200, headers={"Allow": "GET, POST" if "/media" in path else "GET, POST, PUT, DELETE"})
        if path.endswith("/users/me"):
            return httpx.Response(200, json={"id": 7, "capabilities": self.capabilities})
        if path.endswith("/system_status"):
            return httpx.Response(200, json={"environment": {"max_upload_size": 64 * 1024 * 1024}})
        if "/wp/v2/media" in path:
            if method == "GET":
                term = request.url.params["search"]
                return httpx.Response(200, json=[{"id": i, "source_url": u} for i, u in self.library.items() if term in self.titles[i]])
            name = re.search(rb'filename="([^"]+)"', request.content)[1].decode()
            self.next_id += 1
            self.library[self.next_id] = ORIGIN + "/wp-content/uploads/2026/12/" + name
            self.titles[self.next_id] = re.search(rb'name="title"\r\n\r\n([^\r]*)', request.content)[1].decode()
            return httpx.Response(201, json={"id": self.next_id, "source_url": self.library[self.next_id]})
        if path.endswith("/products/categories"):
            return httpx.Response(200, json=self.categories)
        if path.endswith("/products/attributes"):
            return httpx.Response(200, json=self.attributes)
        if path.endswith("/products"):
            if method == "GET":
                rows = [self.product] if self.product and self.product["status"] != "trash" else []
                return httpx.Response(200, json=[deepcopy(r) for r in rows if r["sku"] == request.url.params["sku"]])
            payload = json.loads(request.content)
            self.created.append(payload)
            if self.strip_code:   # filtro do WordPress (kses): tira as tags, o texto do código fica
                payload = {**payload, "description": re.sub(r"</?(script|style)[^>]*>", "", payload["description"])}
            self.product = {"id": 9001, "permalink": ORIGIN + "/produto/ft-2405", **deepcopy(payload),
                            "categories": [{"id": c["id"]} for c in payload.get("categories", [])],
                            "images": [{"id": i["id"], "src": self.library[i["id"]]} for i in payload.get("images", [])],
                            "meta_data": [{"id": 1, **m} for m in payload.get("meta_data", [])]}
            if self.lose_create: raise httpx.ReadTimeout("perdida", request=request)
            return httpx.Response(201, json=deepcopy(self.product))
        if re.search(r"/products/\d+$", path):
            if method == "DELETE":
                self.deleted.append(path); self.product["status"] = "trash"
                return httpx.Response(200, json=deepcopy(self.product))
            if method == "PUT":
                self.updates.append(json.loads(request.content)); self.product.update(self.updates[-1])
                return httpx.Response(200, json=deepcopy(self.product))
            return httpx.Response(200, json=deepcopy(self.product))
        raise AssertionError((method, path))


@pytest.fixture
def settings():
    return StoreSettings(_env_file=None, CHOICE_WC_URL=ORIGIN, CHOICE_WC_KEY="ck_test", CHOICE_WC_SECRET="cs_test",
                         CHOICE_WP_USER="user", CHOICE_WP_APP_PASSWORD="app_password", PRM_STORE_ORGANIZATION_ID="org")


@pytest.fixture
def jobs(tmp_path):
    return Jobs(PublishSettings(_env_file=None, enabled=True, staging_origin=ORIGIN, staging_sku=SKU, storage_dir=str(tmp_path / "q")))


def drain(jobs, settings, store):
    while process_one(jobs, settings, httpx.MockTransport(store.handle)): pass


def preview(jobs, settings, store, raw=None, create=True):
    identifier = jobs.create("choice", "org", "owner", None, raw or package(), settings, identification="folder",
                             archive_name="lote.zip", scope={"gallery": True, "documents": True, "main": True}, create=create)
    drain(jobs, settings, store)
    return identifier, jobs.detail(identifier, "org", "owner")["items"][0]


def test_sheet_price_and_description_rules():
    fields, warnings = parse_sheet(SHEET + "Cor do LED: verde\n\nGarantia: 1 ano\n")
    assert fields["name"] == "Fonte Chaveada 24V 5A" and fields["categories"] == ["Fontes > Fontes Chaveadas"]
    assert fields["short"] == "Fonte para trilho DIN.\nSaída protegida contra curto."
    assert fields["attributes"] == [{"name": "Tensão", "values": ["24 V"]}, {"name": "Corrente", "values": ["5 A"]}]
    assert any("Cor do LED" in w for w in warnings)
    assert parse_price("R$ 1.159,90") == "1159.90" and parse_price("159,9") == "159.90" and parse_price("") == ""
    with pytest.raises(ValueError): parse_price("cento e vinte")
    clean, blockers, notes = sanitize_description(DESCRIPTION)
    assert not blockers and not notes and "<font>texto</font>" in clean and "<title>" not in clean and clean.startswith("<h2")
    # Animação: <style>/<script> do <head> e do <body> vão para a loja como foram escritos.
    clean, blockers, notes = sanitize_description(ANIMATED)
    assert not blockers and clean.startswith("<style>@keyframes") and "if (a < b && go)" in clean and "<title>" not in clean
    assert clean.count("<script") == 2 and any("2 <script>, 1 <style>" in n for n in notes)
    assert any("cdn.example.net" in n for n in notes)
    for bad in ('<base href="https://x/">', '<meta http-equiv="refresh" content="0;url=https://x">'):
        assert sanitize_description(bad)[1], bad


def test_new_product_dry_run_reads_only_and_shows_what_will_be_created(jobs, settings):
    store = Store()
    _, item = preview(jobs, settings, store)
    assert item["state"] == "review" and item["create"] and item["product_id"] is None
    assert {m for m, _ in store.methods} == {"GET"}                         # prévia: nenhuma escrita
    dry = item["dry_run"]
    assert dry["scope"] == "create_product" and dry["product"]["status"] == "publish"
    payload = dry["payload"]
    assert payload["sku"] == SKU and payload["status"] == "publish" and payload["regular_price"] == "1159.90"
    assert payload["categories"] == [{"id": 5}, {"id": 6}]
    assert [(a["name"], a.get("id")) for a in payload["attributes"]] == [("Marca", None), ("Tensão", 3), ("Corrente", None)]
    assert "<font>texto</font>" in payload["description"] and payload["short_description"].startswith("<p>Fonte para trilho DIN.<br>")
    assert [(a["name"], a["role"]) for a in dry["images"]["actions"]] == [(f"{SKU}_1.jpg", "main_image"), (f"{SKU}_2.jpg", "gallery")]
    assert [d["label"] for d in dry["documents"]["actions"]] == ["Datasheet"]


def test_approved_new_product_is_created_published_with_photos_and_documents_then_trashed(jobs, settings):
    store = Store()
    identifier, _ = preview(jobs, settings, store)
    jobs.approve(identifier, "org", "owner")
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "done" and item["product_id"] == 9001 and item["result"]["created"]
    assert len(store.created) == 1
    created = store.created[0]
    assert created["status"] == "publish" and created["sku"] == SKU and len(created["images"]) == 2
    wcda = created["meta_data"][0]
    assert wcda["key"] == "_wcda_arquivos" and [d["label"] for d in wcda["value"]] == ["Datasheet"]
    assert item["can_rollback"]
    jobs.request_rollback(identifier, "org", "owner", [SKU], confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "rolled_back" and store.deleted == ["/wp-json/wc/v3/products/9001"]
    assert store.product["status"] == "trash" and len(store.library) == 3   # mídias ficam na biblioteca


def test_lost_create_response_is_reconciled_without_creating_twice(jobs, settings):
    store = Store(); store.lose_create = True
    identifier, _ = preview(jobs, settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "done" and len(store.created) == 1


def test_existing_sku_is_never_recreated(jobs, settings):
    store = Store()
    identifier, _ = preview(jobs, settings, store)
    jobs.approve(identifier, "org", "owner")
    store.product = {"id": 77, "sku": SKU, "status": "publish", "images": [], "meta_data": []}   # alguém cadastrou antes
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "error" and "passou a existir" in item["error"] and not store.created


def test_edited_product_is_not_trashed(jobs, settings):
    store = Store()
    identifier, _ = preview(jobs, settings, store)
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    store.product["regular_price"] = "999.00"
    jobs.request_rollback(identifier, "org", "owner", [SKU], confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "rollback_error" and "alterado na loja" in item["error"] and not store.deleted


@pytest.mark.parametrize("sheet,images,expected", [
    ("Categoria: Fontes\n", ("_1",), "sem Título"),
    ("Título: X\n", ("_1",), "sem Categoria"),
    ("Título: X\nCategoria: Inexistente\n", ("_1",), "Categoria ausente"),
    (SHEET, ("_2",), "Sem foto principal"),
    ("Título: <script>x</script>\nCategoria: Fontes\n", ("_1",), "não podem conter"),
])
def test_incomplete_new_product_is_blocked(jobs, settings, sheet, images, expected):
    store = Store()
    _, item = preview(jobs, settings, store, package(sheet=sheet, images=images))
    assert item["state"] == "blocked" and any(expected in b for b in item["blockers"]), item["blockers"]


def test_without_the_option_a_missing_sku_still_waits(jobs, settings):
    store = Store()
    _, item = preview(jobs, settings, store, create=False)
    assert item["state"] == "awaiting_product" and "Produto novo" in item["error"] and not store.created


def test_animated_description_is_created_as_draft_checked_and_then_published(jobs, settings):
    store = Store()
    identifier, item = preview(jobs, settings, store, package(description=ANIMATED))
    assert item["state"] == "review" and any("animação" in w for w in item["warnings"])
    assert "Como funciona" in item["dry_run"]["product"]["description_text"]
    assert "console" not in item["dry_run"]["product"]["description_text"]          # prévia mostra texto, não código
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "done", item["error"]
    assert store.created[0]["status"] == "draft" and store.updates == [{"status": "publish"}]
    assert store.product["status"] == "publish" and "if (a < b && go)" in store.product["description"]
    jobs.request_rollback(identifier, "org", "owner", [SKU], confirmed=True)
    drain(jobs, settings, store)
    assert jobs.detail(identifier, "org", "owner")["items"][0]["state"] == "rolled_back"


def test_store_that_strips_the_animation_keeps_the_product_as_draft(jobs, settings):
    store = Store(); store.strip_code = True
    identifier, _ = preview(jobs, settings, store, package(description=ANIMATED))
    jobs.approve(identifier, "org", "owner"); jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] == "error" and "RASCUNHO" in item["error"]
    assert store.product["status"] == "draft" and not store.updates                  # nunca publicado quebrado
    assert item["can_rollback"]
    jobs.request_rollback(identifier, "org", "owner", [SKU], confirmed=True)
    drain(jobs, settings, store)
    assert store.product["status"] == "trash"


def test_new_product_supports_ean_tags_hide_price_and_seo(jobs, settings):
    class TagStore(Store):
        def __init__(self):
            super().__init__()
            self.tags = [{"id": 11, "name": "choice"}]
            self.tag_posts = []

        def handle(self, request):
            path, method = request.url.path, request.method
            if path.endswith("/products/tags"):
                self.methods.append((method, path))
                if method == "GET":
                    q = (request.url.params.get("search") or "").strip().lower()
                    return httpx.Response(200, json=[t for t in self.tags if q in t["name"].lower()])
                body = json.loads(request.content)
                self.tag_posts.append(body["name"])
                if body["name"].lower() == "dup":
                    return httpx.Response(400, json={"code": "term_exists", "data": {"resource_id": 22}})
                new_id = 30 + len(self.tags)
                tag = {"id": new_id, "name": body["name"]}
                self.tags.append(tag)
                return httpx.Response(201, json=tag)
            return super().handle(request)

    rich_sheet = """Título: Decapador Teste 10270
Categoria: Fontes > Fontes Chaveadas
Descrição curta: Decapador manual.
EAN: 4011391102705
Tags: choice | jokari | dup
Ocultar preço: yes
SEO título: Decapador Teste | Choice
SEO descrição: Descrição SEO completa do produto.
Atributo Tensão: 24 V
"""
    store = TagStore()
    identifier, item = preview(jobs, settings, store, package(sheet=rich_sheet))
    assert item["state"] == "review", item["error"]
    assert not store.tag_posts  # Dry Run must never create tags
    p_preview = item["dry_run"]["product"]
    assert p_preview["ean"] == "4011391102705"
    assert p_preview["tags"] == ["choice", "jokari", "dup"]
    assert p_preview["hide_price"] is True
    assert p_preview["seo_title"] == "Decapador Teste | Choice"
    assert p_preview["seo_description"] == "Descrição SEO completa do produto."

    jobs.approve(identifier, "org", "owner")
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    drain(jobs, settings, store)
    done = jobs.detail(identifier, "org", "owner")["items"][0]
    assert done["state"] == "done", done["error"]
    assert len(store.created) == 1
    sent = store.created[0]
    assert sent["global_unique_id"] == "4011391102705"
    assert {t["id"] for t in sent["tags"]} == {11, 22, 31}
    assert store.tag_posts == ["jokari", "dup"]
    metas = {m["key"]: m["value"] for m in sent["meta_data"]}
    assert metas["_hide_product_price"] == "yes"
    assert metas["_yoast_wpseo_title"] == "Decapador Teste | Choice"
    assert metas["_yoast_wpseo_metadesc"] == "Descrição SEO completa do produto."
    assert "_wcda_arquivos" in metas and len(metas["_wcda_arquivos"]) == 1
    # Rollback still works cleanly
    jobs.request_rollback(identifier, "org", "owner", [SKU], confirmed=True)
    drain(jobs, settings, store)
    assert jobs.detail(identifier, "org", "owner")["items"][0]["state"] == "rolled_back"
