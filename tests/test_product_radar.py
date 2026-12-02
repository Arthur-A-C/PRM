import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth, require_module_access
from app.models.identity import LoginSession, Organization, User
from app.models.product_radar import RADAR_MODELS, RadarEvidence, RadarProduct, RadarSearch, RadarSource
from app.routers import commercial_flow, product_radar
from app.services import radar_service
from app.services.radar_compare import classify
from app.services.radar_discovery import ConfiguredSiteProvider, DiscoveryResult
from app.services.radar_extract import canonical_key, extract_product
from app.services.security import hash_secret
from app.services.supplier_web import Blocked, check_url

H = {"X-CSRF-Token": "csrf"}


@pytest.fixture
def radar_db():
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (Organization.__table__, User.__table__, LoginSession.__table__, *(m.__table__ for m in RADAR_MODELS)):
        table.create(engine)
    session = Session(engine)
    org = Organization(name="PRM"); other = Organization(name="Outra")
    session.add_all([org, other]); session.flush()
    user = User(organization_id=org.id, name="Gestor", email="g@prm.test", password_hash="x", role="gestor", active=True)
    seller = User(organization_id=org.id, name="Vendedor", email="v@prm.test", password_hash="x", role="vendedor", active=True)
    outsider = User(organization_id=other.id, name="Outro", email="o@prm.test", password_hash="x", role="gestor", active=True)
    session.add_all([user, seller, outsider]); session.commit()
    yield SimpleNamespace(db=session, engine=engine, org=org, other=other, user=user, seller=seller, outsider=outsider)
    session.close(); engine.dispose()


@pytest.fixture
def radar_api(radar_db):
    app = FastAPI(); app.include_router(product_radar.router, dependencies=[Depends(require_module_access)])
    app.include_router(commercial_flow.router, dependencies=[Depends(require_module_access)])
    auth = SimpleNamespace(user=radar_db.user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_current_auth] = lambda: auth
    app.dependency_overrides[get_db_session] = lambda: radar_db.db
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    radar_db.web, radar_db.auth = TestClient(app), auth
    return radar_db


def jsonld_page(name="IPC X", sku="PX-10"):
    return f'''<html><head><script type="application/ld+json">{{"@context":"https://schema.org","@type":"Product","name":"{name}","sku":"{sku}","brand":{{"@type":"Brand","name":"Acme"}},"model":"X10","description":"Computador industrial","image":"/x.jpg","offers":{{"price":"1250.50","priceCurrency":"BRL"}},"additionalProperty":[{{"@type":"PropertyValue","name":"RAM","value":"16 GB"}}]}}</script></head><body><h1>{name}</h1></body></html>'''


def test_extracts_verifiable_jsonld_product_without_copying_page():
    product = extract_product("https://loja.example/produto/x", jsonld_page(), "Loja Brasil")
    assert product["title"] == "IPC X" and product["part_number"] == "PX-10"
    assert product["brand"] == "Acme" and product["specifications"] == {"RAM": "16 GB"}
    assert str(product["price"]) == "1250.50" and product["image_url"] == "https://loja.example/x.jpg"
    assert "<html" not in json.dumps(product, default=str)


def test_description_drops_html_markup_from_jsonld():
    page = jsonld_page().replace('"Computador industrial"', '"&lt;p&gt;Computador <b>industrial</b>&lt;/p&gt;"')
    product = extract_product("https://loja.example/produto/x", page, "Loja Brasil")
    assert product["description"] == "Computador industrial"


def test_numeric_reseller_sku_does_not_replace_manufacturer_code_in_title():
    page = jsonld_page("CPU226 SIMATIC S7-200 6ES7 216-2AD23-0XB0 SIEMENS", "2092")
    product = extract_product("https://loja.example/produto/cpu226", page, "Loja Brasil")
    assert product["part_number"] == "6ES7 216-2AD23-0XB0"
    match = classify(product, [{"item_id": str(uuid.uuid4()), "record_key": "6ES7-216-2AD23-0XB0",  # gitleaks:allow (valor fictício de teste)
        "brand_claimed": "Acme", "title_original": product["title"], "source_id": "choice"}])
    assert match["status"] == "registered"


@pytest.mark.parametrize(("title", "expected"), [
    ("CLP Atos Expert DX 2450.10/S 24VCC", "2450.10/S"),
    ("INVERSOR MICROMASTER 420 6SE6420-2UC22-2BA1 3CV 200-240V", "6SE6420-2UC22-2BA1"),
])
def test_title_code_ignores_voltage_and_power_specs(title, expected):
    product = extract_product("https://loja.example/produto/item", jsonld_page(title, "2092"), "Loja")
    assert product["part_number"] == expected


def test_page_url_is_not_accepted_as_product_image():
    page = '''<script type="application/ld+json">{"@type":"Product","name":"S7-1200",
      "sku":"S7-1200","image":"https://loja.example/produto/s7-1200"}</script>'''
    product = extract_product("https://loja.example/produto/s7-1200", page, "Loja")
    assert product["image_url"] == ""


def test_extractor_does_not_invent_product_from_generic_page():
    assert extract_product("https://empresa.example/sobre", "<title>Empresa</title><h1>Sobre nós</h1><p>Institucional</p>") is None


def test_deduplication_uses_brand_and_manufacturer_code_across_retailers():
    one = {"brand": "Ácme", "part_number": "PX-10", "source_url": "https://a.example/produto/1"}
    two = {"brand": "ACME", "part_number": "px 10", "source_url": "https://b.example/item/9"}
    assert canonical_key(one) == canonical_key(two)


def test_comparison_is_conservative_about_novelty():
    product = {"title": "IPC X", "brand": "Acme", "part_number": "PX-10", "model": "", "category": "IPC", "specifications": {}}
    match = classify(product, [{"item_id": str(uuid.uuid4()), "record_key": "PX-10", "brand_claimed": "Acme", "title_original": "IPC X", "source_id": "choice"}])
    assert match["status"] == "registered" and match["score"] == 1
    assert classify(product, [])["status"] == "potential_novelty"
    assert classify({"title": "Produto sem identificador", "specifications": {}}, [])["status"] == "undetermined"


def test_private_and_cloud_metadata_addresses_are_blocked(monkeypatch):
    monkeypatch.setattr("app.services.supplier_web.resolve", lambda *_: [(None, None, None, None, ("169.254.169.254", 443))])
    with pytest.raises(Blocked): check_url("https://metadata.google.internal/latest")
    with pytest.raises(Blocked): check_url("http://127.0.0.1/admin")


def test_configured_provider_reads_robots_sitemap_and_product_without_general_search():
    def handler(request):
        paths = {"/robots.txt": "User-agent: *\nAllow: /", "/sitemap.xml": "<urlset><url><loc>https://loja.example/produto/x</loc></url></urlset>",
                 "/produto/x": jsonld_page()}
        return httpx.Response(200, text=paths.get(request.url.path, ""), headers={"content-type": "text/html"})
    settings = Settings(_env_file=None, radar_fetch_timeout_seconds=5)
    provider = ConfiguredSiteProvider(settings, transport=httpx.MockTransport(handler), guard=lambda u: u, sleeper=lambda _: None)
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", config={}, rate_limit_seconds=0)
    result = provider.discover(source, {"keyword": "industrial"}, 10)
    assert result.pages == 1 and len(result.products) == 1 and result.products[0]["part_number"] == "PX-10"


def test_configured_provider_expands_sitemap_index_and_explains_discards():
    """Shopify/Yoast publicam /sitemap.xml como ÍNDICE: as URLs são outros sitemaps. Antes eram lidas como páginas
    e tudo era descartado sem explicação (0 produtos)."""
    index = ("<sitemapindex><sitemap><loc>https://loja.example/sitemap_blogs_1.xml</loc></sitemap>"
             "<sitemap><loc>https://loja.example/es/sitemap_products_1.xml</loc></sitemap>"
             "<sitemap><loc>https://loja.example/sitemap_products_1.xml</loc></sitemap></sitemapindex>")
    products = ("<urlset><url><loc>https://loja.example/products/x</loc></url>"
                "<url><loc>https://loja.example/products/sobre</loc></url></urlset>")
    fetched = []

    def handler(request):
        fetched.append(request.url.path)
        paths = {"/robots.txt": "User-agent: *\nAllow: /", "/sitemap.xml": index, "/sitemap_products_1.xml": products,
                 "/es/sitemap_products_1.xml": products, "/sitemap_blogs_1.xml": "<urlset></urlset>",
                 "/products/x": jsonld_page(), "/products/sobre": "<title>Sobre</title><h1>Sobre nós</h1>"}
        return httpx.Response(200, text=paths.get(request.url.path, ""), headers={"content-type": "text/html"})
    settings = Settings(_env_file=None, radar_fetch_timeout_seconds=5)
    provider = ConfiguredSiteProvider(settings, transport=httpx.MockTransport(handler), guard=lambda u: u, sleeper=lambda _: None)
    seen = []
    provider.progress = lambda result, url: seen.append((result.pages, url))
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", config={}, rate_limit_seconds=0)
    result = provider.discover(source, {}, 10)
    assert "/sitemap_products_1.xml" in fetched and "/es/sitemap_products_1.xml" not in fetched  # sem cópia traduzida
    assert [p["part_number"] for p in result.products] == ["PX-10"] and result.pages == 2
    assert result.reasons == {"página sem dados de produto (institucional ou sem ficha)":
                              {"count": 1, "examples": ["https://loja.example/products/sobre"]}}
    assert any("índice com 3 sitemap(s)" in n for n in result.notes) and any("na fila" in n for n in result.notes)
    assert seen and seen[-1][0] == 2  # progresso ao vivo chega à tela


def test_full_site_collection_reads_every_product_sitemap_without_translations():
    """Concorrente: cada coleta lê o site inteiro. Todos os sitemaps de produto do idioma principal, nenhuma cópia /es/."""
    index = "<sitemapindex>" + "".join(f"<sitemap><loc>https://loja.example/{p}</loc></sitemap>" for p in (
        "sitemap_pages_1.xml", "es/sitemap_products_1.xml", "sitemap_products_1.xml", "sitemap_products_2.xml")) + "</sitemapindex>"
    def urlset(paths): return "<urlset>" + "".join(f"<url><loc>https://loja.example{p}</loc></url>" for p in paths) + "</urlset>"
    first = [f"/products/a{i}" for i in range(200)]
    second = [f"/products/b{i}" for i in range(150)]
    fetched = []

    def handler(request):
        path = request.url.path; fetched.append(path)
        if path == "/robots.txt": return httpx.Response(200, text="User-agent: *\nAllow: /")
        if path == "/sitemap.xml": return httpx.Response(200, text=index)
        if path == "/sitemap_products_1.xml": return httpx.Response(200, text=urlset(first))
        if path == "/sitemap_products_2.xml": return httpx.Response(200, text=urlset(second))
        if path.startswith("/products/"): return httpx.Response(200, text=jsonld_page(name="Item " + path[10:], sku="PX-" + path[10:]))
        return httpx.Response(200, text=urlset(["/es/products/a1"]))
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", rate_limit_seconds=0,
                             config={"seed_urls": [], "follow_links": True})
    result = provider_with(handler).discover(source, {"full_site": True}, 20000)
    assert len(result.products) == 350 and result.pages == 350
    assert "/es/sitemap_products_1.xml" not in fetched and "/sitemap_pages_1.xml" not in fetched
    assert not any(p.startswith("/es/") for p in fetched)


def test_full_site_collection_without_sitemap_crawls_listings_and_pagination():
    pages = {"/": '<a href="/categoria/clp">CLP</a><a href="/sobre">Sobre</a>',
             "/categoria/clp": '<a href="/produto/x1">x1</a><a href="/categoria/clp?page=2">2</a>',
             "/categoria/clp?page=2": '<a href="/produto/x2">x2</a><a href="/es/produto/x2">es</a>',
             "/sobre": "<title>Sobre</title>"}

    def handler(request):
        path = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        if path == "/robots.txt": return httpx.Response(404)
        if path == "/sitemap.xml": return httpx.Response(404)
        if path.startswith("/produto/"): return httpx.Response(200, text=jsonld_page(name=path, sku="PX-" + path[-1]))
        return httpx.Response(200, text=pages.get(path, ""), headers={"content-type": "text/html"})
    source = SimpleNamespace(base_url="https://loja.example/", name="Loja", rate_limit_seconds=0, config={})
    result = provider_with(handler).discover(source, {"full_site": True}, 20000)
    assert sorted(p["source_url"] for p in result.products) == ["https://loja.example/produto/x1", "https://loja.example/produto/x2"]


def test_configured_provider_does_not_follow_redirect_to_another_site():
    def handler(request):
        if request.url.path == "/robots.txt": return httpx.Response(404)
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text="<urlset><url><loc>https://loja.example/produto/x</loc></url></urlset>")
        return httpx.Response(302, headers={"location": "https://other.example/product"})
    settings = Settings(_env_file=None, radar_fetch_timeout_seconds=5)
    provider = ConfiguredSiteProvider(settings, transport=httpx.MockTransport(handler), guard=lambda u: u, sleeper=lambda _: None)
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", config={}, rate_limit_seconds=0)
    result = provider.discover(source, {}, 10)
    assert result.products == [] and result.pages == 0 and result.errors


def test_sources_require_csrf_management_and_are_tenant_scoped(radar_api):
    body = {"name": "Loja Brasil", "base_url": "https://loja.example", "region": "Brasil", "active": True,
            "rate_limit_seconds": 1, "seed_urls": [], "sitemap_url": ""}
    assert radar_api.web.post("/api/v1/radar/sources", json=body).status_code == 403
    created = radar_api.web.post("/api/v1/radar/sources", json=body, headers=H)
    assert created.status_code == 201, created.text
    radar_api.db.add(RadarSource(organization_id=radar_api.other.id, name="Segredo", base_url="https://other.example")); radar_api.db.commit()
    listed = radar_api.web.get("/api/v1/radar/sources").json()["items"]
    assert [x["name"] for x in listed] == ["Loja Brasil"]
    radar_api.auth.user = radar_api.seller
    assert radar_api.web.post("/api/v1/radar/sources", json={**body, "base_url": "https://seller.example"}, headers=H).status_code == 403


def create_source(db, org, name="Fonte"):
    value = RadarSource(organization_id=org.id, name=name, base_url=f"https://{name.lower()}.example", active=True,
                        rate_limit_seconds=0, config={"seed_urls": [f"https://{name.lower()}.example/produto/x"]})
    db.add(value); db.commit(); return value


def test_search_limit_duplicate_active_run_and_cancellation(radar_api):
    source = create_source(radar_api.db, radar_api.org)
    body = {"keyword": "industrial", "max_products": 50, "source_ids": [str(source.id)]}
    first = radar_api.web.post("/api/v1/radar/searches", json=body, headers=H)
    assert first.status_code == 202 and first.json()["created"] is True
    again = radar_api.web.post("/api/v1/radar/searches", json=body, headers=H)
    assert again.status_code == 202 and again.json()["created"] is False and again.json()["id"] == first.json()["id"]
    too_many = radar_api.web.post("/api/v1/radar/searches", json={**body, "max_products": 51}, headers=H)
    assert too_many.status_code == 422
    cancelled = radar_api.web.post(f"/api/v1/radar/searches/{first.json()['id']}/cancel", headers=H)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"


def test_missing_brave_and_anthropic_are_reported_without_fake_coverage(radar_api):
    value = radar_api.web.get("/api/v1/radar/config").json()
    assert value["general_search_available"] is False and value["ai_available"] is False
    assert "Busca automática indisponível" in value["coverage_message"] and "nenhum resultado é simulado" in value["coverage_message"]
    assert value["search_provider"]["configured"] is False and "PRM_RADAR_BRAVE_API_KEY" in value["search_provider"]["message"]


def test_source_network_error_is_recorded_and_other_work_can_finish(radar_api):
    source = create_source(radar_api.db, radar_api.org)
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {"keyword": "ipc"}, [source.id], 5)
    class Broken:
        def discover(self, *_args, **_kwargs): raise RuntimeError("timeout controlado")
    finished = radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None), provider_factory=Broken)
    assert finished.status == "completed" and finished.metrics["errors"] == 1
    assert finished.metrics["source_errors"][0]["source"] == "Fonte"


def test_worker_honors_cancellation_before_any_provider_call(radar_api):
    source = create_source(radar_api.db, radar_api.org)
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {"keyword": "ipc"}, [source.id], 5)
    search.cancel_requested = True; radar_api.db.commit()
    class Never:
        def __init__(self): raise AssertionError("provider must not be created")
    finished = radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None), provider_factory=Never)
    assert finished.status == "cancelled"


def test_worker_persists_discovery_deduplicates_and_never_calls_ai_or_store(radar_api, monkeypatch):
    source = create_source(radar_api.db, radar_api.org)
    criteria = {"keyword": "industrial", "use_ai": False}
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, criteria, [source.id], 10)
    product = extract_product("https://fonte.example/produto/x", jsonld_page(), "Fonte")
    class Fake:
        def discover(self, *_args, **_kwargs): return DiscoveryResult(products=[product], pages=1)
    monkeypatch.setattr(radar_service, "catalog_candidates", lambda *_: [])
    finished = radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None), provider_factory=Fake)
    assert finished.status == "completed" and finished.metrics["extracted"] == 1
    assert radar_api.db.scalar(select(func.count()).select_from(RadarProduct)) == 1
    assert radar_api.db.scalar(select(func.count()).select_from(RadarEvidence)) == 1
    second, _ = radar_service.create_search(radar_api.db, radar_api.user, {**criteria, "brand": "Acme"}, [source.id], 10)
    radar_service.execute_search(radar_api.db, second.id, Settings(_env_file=None), provider_factory=Fake)
    assert radar_api.db.scalar(select(func.count()).select_from(RadarProduct)) == 1
    assert radar_api.db.scalar(select(func.count()).select_from(RadarEvidence)) == 2


def test_worker_records_live_progress_and_why_pages_were_discarded(radar_api, monkeypatch):
    from app.services.commercial_flow import serialize_search_brief
    source = create_source(radar_api.db, radar_api.org)
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {}, [source.id], 10)
    live = []

    class Fake:
        def discover(self, *_args, **_kwargs):
            result = DiscoveryResult(pages=2, notes=["Sitemap lido: 2 página(s) encontrada(s)."])
            result.drop("página sem dados de produto (institucional ou sem ficha)", "https://fonte.example/sobre")
            self.progress(result, "https://fonte.example/sobre")  # o worker grava o andamento no meio da coleta
            radar_api.db.refresh(search); live.append(serialize_search_brief(search)["live"])
            return result
    finished = radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None), provider_factory=Fake)
    assert live[0]["url"] == "https://fonte.example/sobre" and live[0]["pages"] == 2 and live[0]["discarded"] == 1
    brief = serialize_search_brief(finished)
    assert finished.status == "completed" and brief["live"] is None and "live" not in finished.metrics
    assert brief["discard_reasons"] == [{"reason": "página sem dados de produto (institucional ou sem ficha)",
                                         "count": 1, "examples": ["https://fonte.example/sobre"]}]
    assert brief["notes"] == ["Fonte: Sitemap lido: 2 página(s) encontrada(s)."] and brief["discarded"] == 1


def test_full_site_collection_saves_products_while_running_and_keeps_them_on_cancel(radar_api, monkeypatch):
    source = create_source(radar_api.db, radar_api.org)
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {"full_site": True}, [source.id], 20000)
    monkeypatch.setattr(radar_service, "catalog_candidates", lambda *_: [])
    saved_during_run = []

    class Fake:
        def discover(self, *_args, **_kwargs):
            result = DiscoveryResult(pages=3)
            for i in range(3):
                result.products.append(extract_product(f"https://fonte.example/produto/{i}", jsonld_page(sku=f"PX-{i}"), "Fonte"))
            self.progress(result, "")
            saved_during_run.append(radar_api.db.scalar(select(func.count()).select_from(RadarEvidence)))
            result.products.append(extract_product("https://fonte.example/produto/9", jsonld_page(sku="PX-9"), "Fonte"))
            search.cancel_requested = True; radar_api.db.commit()     # gestor clicou em "Parar coleta"
            return result
    finished = radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None), provider_factory=Fake)
    assert saved_during_run == [3]                       # gravados durante a coleta, antes de terminar
    assert finished.status == "cancelled" and finished.metrics["extracted"] == 4
    assert radar_api.db.scalar(select(func.count()).select_from(RadarEvidence)) == 4


def test_competitor_collection_is_full_site_by_default(radar_api):
    source = create_source(radar_api.db, radar_api.org)
    source.config = {**source.config, "competitor": {"segment": ""}}; radar_api.db.commit()
    response = radar_api.web.post(f"/api/v1/comercial/concorrentes/{source.id}/coletas", json={}, headers=H)
    assert response.status_code == 202, response.text
    search = radar_api.db.get(RadarSearch, uuid.UUID(response.json()["id"]))
    assert search.criteria["full_site"] is True and search.max_products == Settings(_env_file=None).competitor_max_products


def test_worker_clears_legacy_page_url_mistaken_for_image(radar_api, monkeypatch):
    source = create_source(radar_api.db, radar_api.org)
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {}, [source.id], 2)
    product = extract_product("https://fonte.example/produto/x", jsonld_page(), "Fonte")
    product["image_url"] = ""
    timestamp = radar_service.now()
    stored = RadarProduct(organization_id=radar_api.org.id, canonical_key=canonical_key(product), title=product["title"],
        source_url=product["source_url"], image_url=product["source_url"], first_seen_at=timestamp, last_seen_at=timestamp)
    radar_api.db.add(stored); radar_api.db.commit()
    class Fake:
        def discover(self, *_args, **_kwargs): return DiscoveryResult(products=[product], pages=1)
    monkeypatch.setattr(radar_service, "catalog_candidates", lambda *_: [])
    radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None), provider_factory=Fake)
    radar_api.db.refresh(stored)
    assert stored.image_url == ""


def test_worker_merges_same_url_when_extractor_identity_improves(radar_api, monkeypatch):
    source = create_source(radar_api.db, radar_api.org)
    base = extract_product("https://fonte.example/produto/cpu", jsonld_page(), "Fonte")
    old = {**base, "part_number": "2092"}
    current = {**base, "part_number": "6ES7 216-2AD23-0XB0"}
    class Fake:
        product = old
        def discover(self, *_args, **_kwargs): return DiscoveryResult(products=[self.product], pages=1)
    monkeypatch.setattr(radar_service, "catalog_candidates", lambda *_: [])
    first, _ = radar_service.create_search(radar_api.db, radar_api.user, {"round": 1}, [source.id], 2)
    radar_service.execute_search(radar_api.db, first.id, Settings(_env_file=None), provider_factory=Fake)
    Fake.product = current
    second, _ = radar_service.create_search(radar_api.db, radar_api.user, {"round": 2}, [source.id], 2)
    radar_service.execute_search(radar_api.db, second.id, Settings(_env_file=None), provider_factory=Fake)
    products = radar_api.db.scalars(select(RadarProduct)).all()
    assert len(products) == 1 and products[0].part_number == current["part_number"]
    assert radar_api.db.scalar(select(func.count()).select_from(RadarEvidence)) == 2


def test_opportunity_validates_responsible_organization_and_audits(radar_api):
    timestamp = radar_service.now()
    product = RadarProduct(organization_id=radar_api.org.id, canonical_key="a" * 64, title="IPC", source_url="https://x.example/p",
                           first_seen_at=timestamp, last_seen_at=timestamp)
    radar_api.db.add(product); radar_api.db.commit()
    invalid = radar_api.web.put(f"/api/v1/radar/products/{product.id}/opportunity", headers=H,
        json={"status": "interesting", "priority": "high", "responsible_user_id": str(radar_api.outsider.id), "notes": "Teste"})
    assert invalid.status_code == 422
    valid = radar_api.web.put(f"/api/v1/radar/products/{product.id}/opportunity", headers=H,
        json={"status": "interesting", "priority": "high", "responsible_user_id": str(radar_api.seller.id), "notes": "Analisar"})
    assert valid.status_code == 200 and valid.json()["responsible_user_id"] == str(radar_api.seller.id)
    detail = radar_api.web.get(f"/api/v1/radar/products/{product.id}").json()
    assert detail["history"][0]["event"] == "opportunity_created"


def test_products_are_completely_isolated_by_organization(radar_api):
    timestamp = radar_service.now()
    radar_api.db.add_all([
        RadarProduct(organization_id=radar_api.org.id, canonical_key="c" * 64, title="Visível", source_url="https://x.example/p", first_seen_at=timestamp, last_seen_at=timestamp),
        RadarProduct(organization_id=radar_api.other.id, canonical_key="d" * 64, title="Segredo", source_url="https://o.example/p", first_seen_at=timestamp, last_seen_at=timestamp),
    ]); radar_api.db.commit()
    data = radar_api.web.get("/api/v1/radar/products").json()
    assert data["total"] == 1 and data["items"][0]["title"] == "Visível"


def test_exports_escape_spreadsheet_formulas(radar_api):
    timestamp = radar_service.now()
    radar_api.db.add(RadarProduct(organization_id=radar_api.org.id, canonical_key="b" * 64, title="=HYPERLINK('x')",
        source_url="https://x.example/p", first_seen_at=timestamp, last_seen_at=timestamp)); radar_api.db.commit()
    csv_response = radar_api.web.get("/api/v1/radar/export.csv")
    assert csv_response.status_code == 200 and "'=HYPERLINK" in csv_response.text
    assert radar_api.web.get("/api/v1/radar/export.xlsx").status_code == 200


def test_premium_interface_contains_four_operational_areas():
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=select_autoescape(["html"]))
    html = env.get_template("shell.html").render(title="Radar de Produtos", user=SimpleNamespace(name="Gestor", role="gestor"),
        nav_items=(("Radar de Produtos", "/radar-produtos"),), active_path="/radar-produtos", csrf_token="token",
        url_for=lambda _name, path: "/static" + path)
    for label in ("Visão geral", "Busca automática", "Produtos encontrados", "Oportunidades salvas"):
        assert label in html
    assert "product-radar.js" in html and "product-radar.css" in html


# --- Homologação para produção (03/11/2026): catálogo real, famílias, Siemens, 429/robots e SSRF ---------------------

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

from app.models.refined_catalog import RefinedCatalogItem, RefinedCatalogRun
from app.services import radar_compare
from app.services.radar_compare import catalog_candidates, identifier_strength
from app.services.radar_discovery import retry_after_seconds
from app.services.radar_extract import _title_part_number, infer_brand


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):
    return "JSON"


@pytest.mark.parametrize(("title", "expected"), [
    ("CPU226 SIMATIC S7-200 6ES7 216-2AD23-0XB0 SIEMENS", "6ES7 216-2AD23-0XB0"),
    ("CLP 6ES7 216 2AD23 0XB0", "6ES7 216 2AD23 0XB0"),
    ("Modulo 6ES7-216-2AD23-0XB0", "6ES7-216-2AD23-0XB0"),
    ("CPU 6ES72162AD230XB0 usada", "6ES72162AD230XB0"),
    ("IHM KTP700 6AV2 123-2GB03-0AX0", "6AV2 123-2GB03-0AX0"),
    ("Inversor 6SL3210-1KE21-3UF1", "6SL3210-1KE21-3UF1"),
    ("Switch SCALANCE 6GK5 208-0BA00-2AB2", "6GK5 208-0BA00-2AB2"),
    ("Contator 3RT2015-1BB41 Siemens", "3RT2015-1BB41"),
])
def test_siemens_order_numbers_keep_their_prefix(title, expected):
    assert _title_part_number(title) == expected


@pytest.mark.parametrize("title", ["Transformador de corrente 1200A/5A", "Estrutura de entrada recorte 65X36MM",
                                   "Fonte 100-240VAC 24VCC"])
def test_ratings_and_dimensions_are_not_manufacturer_codes(title):
    assert _title_part_number(title) == ""


def test_family_only_title_becomes_model_and_is_never_novelty():
    page = jsonld_page("SIMATIC S7-1200 - Partnner Automação Industrial", "").replace(
        '"brand":{"@type":"Brand","name":"Acme"},"model":"X10",', "")
    product = extract_product("https://partnner.example/product/simatic-s7-1200/", page, "Partnner Automação Industrial")
    assert product["part_number"] == "" and product["model"] == "S7-1200"
    match = classify(product, [{"item_id": "1", "record_key": "112000000001", "source_id": "choice",
                                "title_original": "CLP SIMATIC S7-1200 CPU 1214C 6ES7214-1AG40-0XB0"}])
    assert match["status"] == "undetermined" and "família" in match["justification"]
    for title in ("Periferia descentralizada ET 200SP", "CLP CompactLogix 5380", "Inversor WEG CFW500"):
        assert classify({"title": title, "brand": "X", "part_number": _title_part_number(title), "model": "5380"
                         if "5380" in title else ""}, [])["status"] == "undetermined", title


def test_brand_is_inferred_from_title_but_never_from_reseller_name():
    assert infer_brand("Transmissor de Pressão EJA-110E - YOKOGAWA - Partnner", "Partnner Automação") == "Yokogawa"
    assert infer_brand("Cabo WEG 2m", "WEG Distribuidora") == ""
    assert infer_brand("Controlador Allen-Bradley 1761-L32AWA") == "Allen Bradley"


def test_without_brand_a_short_code_is_undetermined_but_a_strong_code_is_novelty():
    assert classify({"title": "Item 2450.10/S", "part_number": "2450.10/S"}, [])["status"] == "undetermined"
    assert classify({"title": "Item 2450.10/S", "brand": "Atos", "part_number": "2450.10/S"}, [])["status"] == "potential_novelty"
    assert classify({"title": "Item 6SL3210-1KE21-3UF1", "part_number": "6SL3210-1KE21-3UF1"}, [])["status"] == "potential_novelty"
    assert identifier_strength("65X36MM") == "" and identifier_strength("2866763") == "short"


OWN_LAYOUT = [  # real catalog layout: internal SKU in record_key, manufacturer code only inside the title
    {"item_id": "a", "record_key": "117015000405", "sku": "117015000405", "source_id": "choice", "brand_claimed": "",
     "title_original": "Módulo de saída 1769-OB16 CompactLogix", "title_search": "modulo de saida 1769 ob16 compactlogix"},
    {"item_id": "b", "record_key": "117015000406", "sku": "117015000406", "source_id": "choice", "brand_claimed": "",
     "title_original": "Módulo de saída 1769-OB16P", "title_search": "modulo de saida 1769 ob16p"},
    {"item_id": "c", "record_key": "117015000407", "sku": "117015000407", "source_id": "choice", "brand_claimed": "",
     "title_original": "Botão PC433T-0-02", "title_search": "botao pc433t 0 02"},
]


def test_manufacturer_code_inside_catalog_title_is_recognised_token_aligned():
    found = classify({"title": "MÓDULO OUTPUT ALLEN BRADLEY 1769OB16", "brand": "Allen Bradley", "part_number": "1769OB16"}, OWN_LAYOUT)
    assert found["status"] == "registered" and found["related"][0]["item_id"] == "a"
    partial = classify({"title": "Módulo 1769-OB1", "brand": "Allen Bradley", "part_number": "1769-OB1"}, OWN_LAYOUT)
    assert partial["status"] != "registered"   # "1769ob1" must not hit "1769 ob16" through a partial token
    short = classify({"title": "Botão PC433T", "brand": "Acme", "part_number": "PC433T"}, OWN_LAYOUT)
    assert short["status"] == "possible_duplicate"


def test_catalog_candidates_find_code_hits_beyond_textual_neighbours(radar_db, monkeypatch):
    for table in (RefinedCatalogRun.__table__, RefinedCatalogItem.__table__):
        table.create(radar_db.engine)
    radar_db.db.add(RefinedCatalogRun(id="run1", organization_id=radar_db.org.id, status="published", manifest={}))
    radar_db.db.flush()
    filler = [{"item_id": str(uuid.uuid4()), "record_key": f"9{i:011d}", "source_id": "choice",
               "title_original": f"Modulo de saida siemens generico {i}", "title_search": f"modulo de saida siemens generico {i}"}
              for i in range(80)]
    for row in filler + OWN_LAYOUT + [{**OWN_LAYOUT[0], "item_id": str(uuid.uuid4()), "record_key": "C1", "source_id": "eco"}]:
        item_id = row["item_id"] if len(row["item_id"]) > 1 else str(uuid.uuid5(uuid.NAMESPACE_URL, row["item_id"]))
        radar_db.db.add(RefinedCatalogItem(run_id="run1", item_id=uuid.UUID(item_id), source_id=row["source_id"],
            record_key=row["record_key"], title_search=row["title_search"], family_id="x", public_catalog=True,
            payload={**row, "item_id": item_id}))
    radar_db.db.commit()
    monkeypatch.setattr(radar_compare, "database_manifest", lambda *_: {"run_id": "run1", "source_registry": {
        "choice": {"kind": "own"}, "eco": {"kind": "competitor"}}})
    monkeypatch.setattr(radar_compare, "source_registry", lambda manifest: manifest["source_registry"])
    product = {"title": "Modulo de saida Siemens 1769-OB16", "brand": "Siemens", "part_number": "1769-OB16"}
    rows = catalog_candidates(radar_db.db, radar_db.org.id, product)
    assert {r["source_id"] for r in rows} == {"choice"}          # competitors never compared
    assert classify(product, rows)["status"] == "registered"     # code hit survives 80 textual neighbours


def provider_with(handler, sleeps=None):
    settings = Settings(_env_file=None, radar_fetch_timeout_seconds=5)
    return ConfiguredSiteProvider(settings, transport=httpx.MockTransport(handler), guard=lambda u: u,
                                  sleeper=(sleeps.append if sleeps is not None else (lambda _: None)))


def test_http_429_stops_the_source_and_requests_a_pause():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt": return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(429, headers={"retry-after": "3600"})
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", rate_limit_seconds=0,
                             config={"seed_urls": [f"https://loja.example/produto/{i}" for i in range(5)]})
    result = provider_with(handler).discover(source, {}, 5)
    assert calls == ["/robots.txt", "/produto/0"] and result.pause_seconds == 3600
    assert any("pediu pausa" in x for x in result.limitations)
    assert retry_after_seconds("120") == 120 and retry_after_seconds("lixo") is None


def test_unreachable_robots_means_nothing_is_crawled():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(503) if request.url.path == "/robots.txt" else httpx.Response(200, text=jsonld_page())
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", rate_limit_seconds=0,
                             config={"seed_urls": ["https://loja.example/produto/x"]})
    result = provider_with(handler).discover(source, {}, 5)
    assert calls == ["/robots.txt"] and result.pages == 0 and "robots.txt inacessível" in result.limitations[0]


def test_robots_crawl_delay_and_disallow_are_honoured():
    sleeps = []
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nCrawl-delay: 7\nDisallow: /produto/privado")
        return httpx.Response(200, text=jsonld_page(), headers={"content-type": "text/html"})
    seeds = ["https://loja.example/produto/a", "https://loja.example/produto/privado", "https://loja.example/produto/b"]
    source = SimpleNamespace(base_url="https://loja.example", name="Loja", rate_limit_seconds=1, config={"seed_urls": seeds})
    result = provider_with(handler, sleeps).discover(source, {}, 5)
    assert result.pages == 2 and result.discarded >= 1 and sleeps == [7.0]
    too_slow = lambda request: httpx.Response(200, text="User-agent: *\nCrawl-delay: 600")
    assert provider_with(too_slow).discover(source, {}, 5).pages == 0


def test_paused_source_is_skipped_by_the_worker(radar_api):
    source = create_source(radar_api.db, radar_api.org)
    class Paused:
        def discover(self, *_a, **_k): return DiscoveryResult(pause_seconds=900, limitations=["pausa"])
    first, _ = radar_service.create_search(radar_api.db, radar_api.user, {"round": 1}, [source.id], 2)
    radar_service.execute_search(radar_api.db, first.id, Settings(_env_file=None), provider_factory=Paused)
    radar_api.db.refresh(source)
    assert "paused_until" in source.config
    class Never:
        def __init__(self): raise AssertionError("paused source must not be crawled")
    second, _ = radar_service.create_search(radar_api.db, radar_api.user, {"round": 2}, [source.id], 2)
    finished = radar_service.execute_search(radar_api.db, second.id, Settings(_env_file=None), provider_factory=Never)
    assert finished.status == "completed" and any("em espera" in x for x in finished.metrics["limitations"]), (source.config, finished.metrics)


@pytest.mark.parametrize("url", ["http://db:5432/", "http://api:8000/api/v1/health", "http://gateway/",
    "http://host.docker.internal/", "http://gateway.docker.internal/", "http://172.17.0.1/", "http://192.168.0.199:8001/",
    "http://10.0.0.5/", "http://[::1]/", "http://169.254.169.254/latest/meta-data", "http://0.0.0.0/",
    "https://loja.example:5432/"])
def test_worker_cannot_reach_docker_services_host_or_lan(url):
    with pytest.raises(Blocked):
        check_url(url)


def test_seller_cannot_take_or_change_someone_elses_opportunity(radar_api):
    timestamp = radar_service.now()
    product = RadarProduct(organization_id=radar_api.org.id, canonical_key="e" * 64, title="IPC", source_url="https://x.example/p",
                           first_seen_at=timestamp, last_seen_at=timestamp)
    radar_api.db.add(product); radar_api.db.commit()
    url = f"/api/v1/radar/products/{product.id}/opportunity"
    radar_api.auth.user = radar_api.seller
    # Vendedor não atribui a outra pessoa.
    assert radar_api.web.put(url, headers=H, json={"responsible_user_id": str(radar_api.user.id)}).status_code == 422
    # Pode assumir uma oportunidade livre para si.
    assert radar_api.web.put(url, headers=H, json={"responsible_user_id": str(radar_api.seller.id)}).status_code == 200
    radar_api.auth.user = radar_api.user
    assert radar_api.web.put(url, headers=H, json={"responsible_user_id": str(radar_api.user.id)}).status_code == 200
    # Depois que a gestora assumiu, o vendedor não altera nem a reatribui.
    radar_api.auth.user = radar_api.seller
    response = radar_api.web.put(url, headers=H, json={"status": "discarded", "responsible_user_id": str(radar_api.seller.id)})
    assert response.status_code == 422
    # Outra organização nem enxerga o produto.
    radar_api.auth.user = radar_api.outsider
    assert radar_api.web.put(url, headers=H, json={"status": "discarded"}).status_code == 404


def test_web_scraping_site_can_be_a_supplier_or_a_competitor(radar_api):
    body = {"name": "Fornecedor X", "base_url": "https://fornecedor.example", "kind": "fornecedor"}
    created = radar_api.web.post("/api/v1/comercial/concorrentes", json=body, headers=H)
    assert created.status_code == 201, created.text and created.json()["kind"] == "fornecedor"
    other = radar_api.web.post("/api/v1/comercial/concorrentes", json={"name": "Rival", "base_url": "https://rival.example"}, headers=H)
    assert other.json()["kind"] == "concorrente"                       # padrão (e cadastros antigos)
    edited = radar_api.web.put(f"/api/v1/comercial/concorrentes/{other.json()['id']}", headers=H,
                               json={"name": "Rival", "base_url": "https://rival.example", "kind": "fornecedor"})
    assert edited.json()["kind"] == "fornecedor"
    assert radar_api.web.post("/api/v1/comercial/concorrentes", headers=H,
                              json={"name": "Y", "base_url": "https://y.example", "kind": "parceiro"}).status_code == 422
    kinds = {c["name"]: c["kind"] for c in radar_api.web.get("/api/v1/comercial/concorrentes").json()["items"]}
    assert kinds == {"Fornecedor X": "fornecedor", "Rival": "fornecedor"}
