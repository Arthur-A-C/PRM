"""Radar 2.0 — descoberta automática. Nenhuma chamada real: buscador e sites via httpx.MockTransport, catálogo sintético."""
import json
import socket
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth, require_module_access
from app.models.identity import LoginSession, Organization, User
from app.models.product_radar import (RADAR_MODELS, RadarEvidence, RadarMarketProfile, RadarProduct, RadarSearch,
                                      RadarSource)
from app.models.refined_catalog import RefinedCatalogItem, RefinedCatalogRun
from app.routers import product_radar
from app.services import radar_service
from app.services.radar_compare import catalog_candidates, classify
from app.services.radar_discovery import ConfiguredSiteProvider
from app.services.radar_profile import build_profile, generate_queries, refresh_profile, segment_queries, type_phrase
from app.services.radar_rank import novelty_kind, relevance
from app.services.radar_search import (CACHE, BraveSearchProvider, SearchError, SearchHit, SearchProvider,
                                       group_candidates, is_brazilian)
from app.services.security import hash_secret
from app.services.supplier_web import check_url

H = {"X-CSRF-Token": "csrf"}


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


def item(title, category, family="unknown", attributes=()):
    return {"title": title, "category": category, "family": family,
            "attributes": [{"canonical_label": k, "raw_value": v} for k, v in attributes]}


CATALOG_A = [
    item("Box PC Industrial Fanless ACME-BX100 – Intel Core i5, 8GB", "Pcs Industriais > Box PC > Fanless", "box_pc",
         [("Refrigeração", "Fanless"), ("Montagem", "Trilho DIN")]),
    item("Box PC Industrial Fanless ACME-BX200 – Intel Core i7, 16GB", "Pcs Industriais > Box PC > Fanless", "box_pc",
         [("Refrigeração", "Fanless"), ("Montagem", "Trilho DIN")]),
    item("Box PC Industrial Fanless ACME-BX300 DIN – Celeron", "Pcs Industriais > Box PC > Fanless", "box_pc",
         [("Refrigeração", "Fanless"), ("Montagem", "Trilho DIN")]),
    item("Switch Ethernet Industrial Gerenciável ACME-SW8 8 portas PoE", "Redes > Switches", "switch",
         [("Gerenciamento", "Gerenciável"), ("Alimentação", "PoE")]),
    item("Switch Ethernet Industrial Gerenciável ACME-SW16 16 portas PoE", "Redes > Switches", "switch",
         [("Gerenciamento", "Gerenciável"), ("Alimentação", "PoE")]),
    item("Switch Ethernet Industrial Gerenciável ACME-SW24 24 portas", "Redes > Switches", "switch",
         [("Gerenciamento", "Gerenciável")]),
    item("Botoeira Plástica 080E90 1 Furo 22mm", "Conectar e Automatizar > Caixas Botoeiras"),
    item("Botoeira Plástica 080E91 2 Furos 22mm", "Conectar e Automatizar > Caixas Botoeiras"),
    item("Botoeira Plástica 080E92 3 Furos 22mm", "Conectar e Automatizar > Caixas Botoeiras"),
]
CATALOG_B = [item(f"Inversor de Frequência Trifásico ZETA-{i}00 5CV", "Acionamentos > Inversores", "drive") for i in range(1, 5)]


def seed_catalog(db, org, run_id, items):
    db.add(RefinedCatalogRun(id=run_id, organization_id=org.id, status="published", manifest={
        "run_id": run_id, "source_registry": {"choice": {"kind": "own", "name": "Choice", "code": "choice"},
                                              "rival": {"kind": "competitor", "name": "Rival", "code": "rival"}},
        "families": {"box_pc": {"label": "Box PC"}, "switch": {"label": "Switch"}, "drive": {"label": "Acionamentos"}}}))
    db.flush()
    for index, row in enumerate(items):
        payload = {"item_id": str(uuid.uuid4()), "source_id": "choice", "record_key": f"11200{index:07d}",
                   "sku": f"11200{index:07d}", "brand_claimed": "", "model_claimed": "", "title_original": row["title"],
                   "title_search": " ".join(row["title"].lower().replace("–", " ").replace(",", " ").split()),
                   "category_original": row["category"], "classification": {"family_id": row["family"]},
                   "attribute_observations": row["attributes"]}
        db.add(RefinedCatalogItem(run_id=run_id, item_id=uuid.UUID(payload["item_id"]), source_id="choice",
            record_key=payload["record_key"], title_search=payload["title_search"], family_id=row["family"],
            public_catalog=True, payload=payload))
    db.commit()


@pytest.fixture
def env():
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (Organization.__table__, User.__table__, LoginSession.__table__, RefinedCatalogRun.__table__,
                  RefinedCatalogItem.__table__, *(m.__table__ for m in RADAR_MODELS)):
        table.create(engine)
    db = Session(engine)
    org, other = Organization(name="PRM"), Organization(name="Outra")
    db.add_all([org, other]); db.flush()
    manager = User(organization_id=org.id, name="Gestor", email="g@prm.test", password_hash="x", role="gestor", active=True)
    seller = User(organization_id=org.id, name="Vendedor", email="v@prm.test", password_hash="x", role="vendedor", active=True)
    outsider = User(organization_id=other.id, name="Outro", email="o@prm.test", password_hash="x", role="gestor", active=True)
    db.add_all([manager, seller, outsider]); db.commit()
    seed_catalog(db, org, "runA", CATALOG_A)
    seed_catalog(db, other, "runB", CATALOG_B)
    CACHE.clear()
    settings = SimpleNamespace(value=Settings(_env_file=None, radar_brave_api_key="test-key-not-real"))
    holder = SimpleNamespace(user=manager)
    app = FastAPI(); app.include_router(product_radar.router, dependencies=[Depends(require_module_access)])
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(
        user=holder.user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_db_session] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings.value
    yield SimpleNamespace(db=db, org=org, other=other, manager=manager, seller=seller, outsider=outsider,
                          web=TestClient(app), holder=holder, settings=settings)
    db.close(); engine.dispose()


def page(name, *, brand="", mpn="", price="1999.90", currency="BRL", lang="pt-BR", category=""):
    node = {"@context": "https://schema.org", "@type": "Product", "name": name, "mpn": mpn, "category": category,
            "offers": {"price": price, "priceCurrency": currency}, "image": "/foto.jpg",
            "additionalProperty": [{"@type": "PropertyValue", "name": "Refrigeração", "value": "Fanless"},
                                   {"@type": "PropertyValue", "name": "Memória RAM", "value": "8 GB"},
                                   {"@type": "PropertyValue", "name": "Montagem", "value": "Trilho DIN"}]}
    if brand: node["brand"] = {"@type": "Brand", "name": brand}
    return f'<html lang="{lang}"><head><script type="application/ld+json">{json.dumps(node)}</script></head><body><h1>{name}</h1></body></html>'


SITES = {
    "loja1.com.br": {"/produto/arc-1": page("Computador Industrial Fanless Advantech ARK-1124H", brand="Advantech", mpn="ARK-1124H-S1A1"),
                     "/produto/bx100": page("Box PC Industrial Fanless ACME-BX100 Core i5", brand="", mpn="ACME-BX100"),
                     "/produto/cam": page("Câmera Termográfica Industrial TX-200 Ethernet", brand="Hikmicro", mpn="TX-200-HM")},
    "loja2.com.br": {"/produto/ark": page("Mini PC Industrial Fanless Advantech ARK-1124H", brand="Advantech", mpn="ARK-1124H-S1A1"),
                     "/produto/s71200": page("SIMATIC S7-1200", brand="", mpn="")},
    "shop.example.com": {"/product/ipc": page("Fanless Industrial PC NX-500", brand="Nexcom", mpn="NX-500-US", currency="USD", lang="en")},
}


def site_transport(calls):
    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        body = SITES.get(request.url.host, {}).get(request.url.path)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)
    return httpx.MockTransport(handler)


class FakeSearch(SearchProvider):
    """Buscador simulado SÓ para testes: devolve URLs fixas; nenhum produto é inventado (vêm das páginas)."""
    code, name = "brave", "Buscador de teste"

    def __init__(self, urls=None, on_search=None):
        self.urls, self.on_search, self.requests_made, self.queries = urls, on_search, 0, []

    @property
    def available(self):
        return True

    def search(self, query, *, count=20):
        self.requests_made += 1; self.queries.append(query)
        if self.on_search: self.on_search(self)
        urls = self.urls if self.urls is not None else [
            "https://loja1.com.br/produto/arc-1", "https://loja1.com.br/produto/bx100", "https://loja1.com.br/produto/cam",
            "https://loja2.com.br/produto/ark", "https://loja2.com.br/produto/s71200", "https://shop.example.com/product/ipc",
            "https://www.youtube.com/watch?v=x", "https://loja1.com.br/manual.pdf"]
        return [SearchHit(url=u, title="", query=query, rank=i) for i, u in enumerate(urls)]


def crawler(calls, guard=lambda u: u):
    settings = Settings(_env_file=None, radar_fetch_timeout_seconds=5)
    return lambda: ConfiguredSiteProvider(settings, transport=site_transport(calls), guard=guard, sleeper=lambda _: None)


# 1-3. Perfil de mercado: catálogo sem marca e com código só no título --------------------------------------------------

def test_market_profile_is_derived_from_own_catalog_without_inventing_brands(env):
    profile = build_profile(env.db, env.org.id)
    keys = {s["key"]: s for s in profile["segments"]}
    assert profile["catalog_items"] == len(CATALOG_A)
    assert {"family:box_pc", "family:switch"} <= set(keys) and any(k.startswith("cat:") for k in keys)
    assert "box pc industrial fanless" in keys["family:box_pc"]["phrases"]
    assert "din" in keys["family:box_pc"]["modifiers"] or "trilho" in keys["family:box_pc"]["modifiers"]
    assert "ACME" in profile["brands"]                       # citada no título; nenhuma marca inventada
    queries = [q for s in profile["segments"] for q in segment_queries(s)]
    assert queries and not any("acme" in q or "bx100" in q or any(ch.isdigit() for ch in q.replace("22mm", "")) for q in queries)
    other = build_profile(env.db, env.other.id)          # isolamento: cada organização só enxerga o próprio catálogo
    assert [s["key"] for s in other["segments"]] == ["family:drive"] and other["catalog_items"] == len(CATALOG_B)


def test_type_phrase_stops_at_codes_and_drops_own_lines():
    assert type_phrase("Box PC Industrial Fanless WEBS-BD12 – Intel") == "box pc industrial fanless"
    assert type_phrase("Painel PC Industrial VISION - PPC-15RI") == "painel pc industrial"
    assert type_phrase("Maçaneta Rotativa para Chave de Segurança 522004") == "macaneta rotativa para chave"


def test_code_present_only_in_catalog_title_is_recognised_as_already_sold(env):
    product = {"title": "Box PC Fanless ACME BX100", "brand": "", "part_number": "ACME-BX100"}
    result = classify(product, catalog_candidates(env.db, env.org.id, product))
    assert result["status"] == "registered"


# 4. Geração de consultas --------------------------------------------------------------------------------------------

def test_queries_rotate_between_runs_and_respect_exclusions_and_selection(env):
    profile = refresh_profile(env.db, env.org.id)
    first = generate_queries(profile, 3)
    second = generate_queries(profile, 3)
    assert len(first) == 3 and first != second                      # cursor gira entre execuções
    assert {q["segment"] for q in first} >= {"family:box_pc", "family:switch"}   # intercala segmentos
    profile.excluded = ["family:switch"]
    assert all(q["segment"] != "family:switch" for q in generate_queries(profile, 20))
    only = generate_queries(profile, 20, selected=["family:box_pc"])
    assert only and {q["segment"] for q in only} == {"family:box_pc"}
    assert len(generate_queries(profile, 2)) == 2


# 5-12. Descoberta sem concorrentes cadastrados, extração, deduplicação, comparação, novidades e famílias -------------

def run_auto(env, fake=None, calls=None, settings=None, guard=lambda u: u, segments=()):
    calls = [] if calls is None else calls
    search, created = radar_service.create_auto_search(env.db, env.manager, {"region": "Brasil", "segments": list(segments)}, 50)
    assert created
    finished = radar_service.execute_search(env.db, search.id, settings or env.settings.value,
                                            provider_factory=crawler(calls, guard), search_provider=fake or FakeSearch())
    return finished, calls


def test_automatic_discovery_works_without_any_registered_source(env):
    assert env.db.scalar(select(func.count()).select_from(RadarSource)) == 0
    finished, calls = run_auto(env)
    m = finished.metrics
    assert finished.status == "completed" and m["phase"] == "done"
    assert m["queries"] == m["queries_planned"] > 0 and m["sites_found"] == 3        # youtube e PDF descartados
    assert not any("youtube" in c or c.endswith(".pdf") for c in calls)
    assert m["foreign_discarded"] == 1                                                  # site sem sinal brasileiro
    products = {p.title: p for p in env.db.scalars(select(RadarProduct))}
    assert "Fanless Industrial PC NX-500" not in products
    sources = env.db.scalars(select(RadarSource)).all()
    assert {s.source_type for s in sources} == {"discovered"} and {s.name for s in sources} >= {"loja1.com.br", "loja2.com.br"}
    # Deduplicação entre sites: mesmo fabricante + código em duas lojas = um produto com duas fontes.
    ark = [p for p in products.values() if p.part_number == "ARK-1124H-S1A1"]
    assert len(ark) == 1 and ark[0].source_count == 2
    # Comparação e tipos de oportunidade.
    assert products["Box PC Industrial Fanless ACME-BX100 Core i5"].novelty_kind == "already_sold"
    assert ark[0].comparison_status == "potential_novelty" and ark[0].novelty_kind == "new_brand"
    assert products["SIMATIC S7-1200"].comparison_status == "undetermined" and products["SIMATIC S7-1200"].novelty_kind is None
    camera = products["Câmera Termográfica Industrial TX-200 Ethernet"]
    assert camera.novelty_kind == "new_category"
    assert m["novelties"] == sum(p.comparison_status == "potential_novelty" for p in products.values())


def test_new_model_of_known_brand_and_equivalent_from_other_brand():
    ours = ["ACME"]
    assert novelty_kind("potential_novelty", "ACME", ours, True) == "new_model"
    assert novelty_kind("potential_novelty", "", ours, True) == "new_model"
    assert novelty_kind("potential_novelty", "Advantech", ours, True) == "new_brand"
    assert novelty_kind("potential_novelty", "Advantech", ours, False) == "new_category"
    assert novelty_kind("equivalent", "Advantech", ours, True) == "equivalent_other_brand"
    assert novelty_kind("equivalent", "ACME", ours, True) == "equivalent"
    assert novelty_kind("registered", "Advantech", ours, True) == "already_sold"
    assert novelty_kind("undetermined", "Advantech", ours, True) is None


def test_ranking_is_explained_and_sources_are_not_presented_as_sales():
    segment = {"label": "Box PC", "count": 140, "share": 0.04}
    product = {"part_number": "ARK-1", "brand": "Advantech", "specifications": {"a": 1, "b": 2, "c": 3}, "price": 10, "image_url": "x"}
    one, reasons_one = relevance(product, status="potential_novelty", kind="new_brand", segment=segment, adherence=0.8, source_count=1)
    three, reasons = relevance(product, status="potential_novelty", kind="new_brand", segment=segment, adherence=0.8, source_count=3)
    sold, _ = relevance(product, status="registered", kind="already_sold", segment=segment, adherence=0.8, source_count=5)
    assert three > one > sold == 5
    text = " ".join(r["text"] for r in reasons)
    assert "não indica volume de vendas" in text and "Box PC" in text and "Advantech" in text
    assert all("vend" not in r["text"] or "não indica" in r["text"] for r in reasons_one)


def test_detail_shows_discovery_history_and_products_sort_by_relevance(env):
    run_auto(env)
    listing = env.web.get("/api/v1/radar/products?order=relevance").json()["items"]
    scores = [x["relevance_score"] for x in listing]
    assert scores == sorted(scores, reverse=True) and listing[0]["novelty_label"]
    ark = next(x for x in listing if x["part_number"] == "ARK-1124H-S1A1")
    detail = env.web.get(f"/api/v1/radar/products/{ark['id']}").json()
    assert {e["search_mode"] for e in detail["evidence"]} == {"auto"} and all(e["query"] for e in detail["evidence"])
    assert detail["relevance_reasons"] and detail["source_count"] == 2
    assert env.web.get("/api/v1/radar/products?novelty_kind=new_brand").json()["total"] >= 1


# 13-14. Isolamento e permissões ---------------------------------------------------------------------------------------

def test_profile_and_discoveries_are_isolated_by_organization(env):
    run_auto(env)
    env.holder.user = env.outsider
    assert env.web.get("/api/v1/radar/products").json()["total"] == 0
    profile = env.web.get("/api/v1/radar/profile").json()["profile"]
    assert [s["key"] for s in profile["segments"]] == ["family:drive"]
    assert env.web.put("/api/v1/radar/profile/exclusions", json={"excluded": ["family:box_pc"]}, headers=H).status_code == 422


def test_only_managers_start_automatic_search_or_change_profile(env):
    env.holder.user = env.seller
    assert env.web.get("/api/v1/radar/profile").status_code == 200
    assert env.web.post("/api/v1/radar/searches", json={"mode": "auto"}, headers=H).status_code == 403
    assert env.web.post("/api/v1/radar/profile/refresh", headers=H).status_code == 403
    assert env.web.put("/api/v1/radar/profile/exclusions", json={"excluded": []}, headers=H).status_code == 403
    env.holder.user = env.manager
    assert env.web.post("/api/v1/radar/searches", json={"mode": "auto"}).status_code == 403          # sem CSRF
    body = {"mode": "auto", "segments": ["family:box_pc"]}
    plan_id = env.web.post("/api/v1/radar/searches/plan", json={"segments": ["family:box_pc"]}, headers=H).json()["plan_id"]
    response = env.web.post("/api/v1/radar/searches", json={**body, "plan_id": plan_id}, headers=H)
    assert response.status_code == 202 and response.json()["criteria"]["mode"] == "auto"
    # clique repetido com o mesmo plano: nunca duplica (plano recusado ou a pesquisa idêntica já na fila)
    again = env.web.post("/api/v1/radar/searches", json={**body, "plan_id": plan_id}, headers=H)
    assert again.status_code == 409 or again.json()["created"] is False
    excluded = env.web.put("/api/v1/radar/profile/exclusions", json={"excluded": ["family:switch"]}, headers=H).json()
    assert excluded["profile"]["excluded"] == ["family:switch"]
    everything = [s["key"] for s in excluded["profile"]["segments"]]
    assert env.web.put("/api/v1/radar/profile/exclusions", json={"excluded": everything}, headers=H).status_code == 422


def test_without_provider_key_automatic_search_is_refused_clearly_and_nothing_is_simulated(env):
    env.settings.value = Settings(_env_file=None)
    config = env.web.get("/api/v1/radar/config").json()
    assert config["search_provider"]["configured"] is False
    response = env.web.post("/api/v1/radar/searches", json={"mode": "auto"}, headers=H)
    assert response.status_code == 409 and "PRM_RADAR_BRAVE_API_KEY" in response.json()["detail"]
    assert env.db.scalar(select(func.count()).select_from(RadarSearch)) == 0
    # Mesmo se a chave sumir depois de enfileirar, o worker falha explicitamente e não cria produtos.
    search, _ = radar_service.create_auto_search(env.db, env.manager, {}, 10)
    finished = radar_service.execute_search(env.db, search.id, Settings(_env_file=None), provider_factory=crawler([]))
    assert finished.status == "failed" and "PRM_RADAR_BRAVE_API_KEY" in finished.error
    assert env.db.scalar(select(func.count()).select_from(RadarProduct)) == 0


# 15. Segurança: URLs do buscador são dados não confiáveis -------------------------------------------------------------

def test_search_results_pointing_to_internal_addresses_are_never_fetched(env, monkeypatch):
    def resolve(host, port):
        if host.endswith(".com.br"): return [(None, None, None, None, ("200.160.2.3", port))]
        raise socket.gaierror("não resolve")
    monkeypatch.setattr("app.services.supplier_web.resolve", resolve)
    fake = FakeSearch(urls=["http://127.0.0.1/produto/a", "http://localhost/produto/b", "http://169.254.169.254/latest/meta-data",
                            "http://10.0.0.8/produto/c", "http://db:5432/produto", "https://intranet.local/produto/d",
                            "https://loja1.com.br:8443/produto/e", "https://user:pw@loja1.com.br/produto/f",
                            "https://loja1.com.br/produto/arc-1"])
    calls = []
    finished, _ = run_auto(env, fake=fake, calls=calls, guard=check_url)
    assert all(c.startswith("https://loja1.com.br/") for c in calls)
    assert env.db.scalar(select(func.count()).select_from(RadarProduct)) == 1
    assert finished.metrics["errors"] >= 1                     # bloqueios registrados, sem quebrar a pesquisa


def test_group_candidates_limits_pages_per_domain_and_domains():
    hits = [SearchHit(url=f"https://loja{d}.com.br/produto/{p}", rank=p) for d in range(6) for p in range(5)]
    batches, dropped = group_candidates(hits, max_per_domain=2, max_domains=3)
    assert len(batches) == 3 and all(len(b.urls) == 2 for b in batches) and dropped == 30 - 6
    assert is_brazilian({"language": ""}, "x.com.br") and not is_brazilian({"price": 1, "currency": "BRL", "language": "en"}, "x.com")
    assert is_brazilian({"price": 1, "currency": "BRL", "language": "pt-BR"}, "x.com") and not is_brazilian({}, "x.pt")


# 16-17. Falhas da Brave e limites de uso ------------------------------------------------------------------------------

def brave(handler, key="segredo-brave-123"):  # gitleaks:allow (valor fictício de teste)
    return BraveSearchProvider(Settings(_env_file=None, radar_brave_api_key=key), transport=httpx.MockTransport(handler), cache=None)


@pytest.mark.parametrize(("status", "code"), [(401, "invalid_key"), (403, "invalid_key"), (402, "quota"),
                                             (429, "rate_limited"), (500, "unavailable"), (418, "http")])
def test_brave_errors_are_typed_and_never_leak_the_key(status, code):
    provider = brave(lambda request: httpx.Response(status, headers={"retry-after": "60"}))
    with pytest.raises(SearchError) as error:
        provider.search("box pc industrial")
    assert error.value.code == code and "segredo-brave-123" not in str(error.value)
    if code == "rate_limited": assert error.value.retry_after == 60


def test_brave_timeout_missing_key_and_successful_parsing_with_cache():
    def timeout(request): raise httpx.ReadTimeout("lento", request=request)
    with pytest.raises(SearchError) as error: brave(timeout).search("x")
    assert error.value.code == "timeout"
    with pytest.raises(SearchError) as error: brave(lambda r: httpx.Response(200), key="").search("x")
    assert error.value.code == "missing_key"
    seen = []
    def ok(request):
        seen.append(request)
        return httpx.Response(200, json={"web": {"results": [{"url": "https://loja.com.br/produto/1", "title": "T", "description": "D"}]}})
    provider = BraveSearchProvider(Settings(_env_file=None, radar_brave_api_key="segredo-brave-123"), transport=httpx.MockTransport(ok))  # gitleaks:allow (valor fictício de teste)
    CACHE.clear()
    first, second = provider.search("box pc fanless"), provider.search("box pc fanless")
    assert [h.url for h in first] == [h.url for h in second] == ["https://loja.com.br/produto/1"]
    assert len(seen) == 1 and provider.requests_made == 1                                  # 2ª vez veio do cache
    params = dict(seen[0].url.params)
    assert params["country"] == "BR" and params["search_lang"] == "pt-br" and "segredo" not in str(seen[0].url)
    assert seen[0].headers["X-Subscription-Token"] == "segredo-brave-123"


def test_daily_and_per_search_query_limits_are_enforced(env):
    settings = Settings(_env_file=None, radar_brave_api_key="k", radar_brave_max_queries_per_search=2,
                        radar_brave_daily_query_limit=3, radar_max_pages_per_domain=1)
    fake = FakeSearch()
    finished, calls = run_auto(env, fake=fake, settings=settings)
    assert finished.metrics["queries"] == 2 == len(fake.queries)
    assert sum(1 for c in calls if "loja1.com.br/produto" in c) == 1                    # 1 página por domínio
    fake2 = FakeSearch()
    second, _ = run_auto(env, fake=fake2, settings=settings, segments=["family:box_pc"])
    assert len(fake2.queries) == 1                                                     # restava 1 consulta no dia
    fake3 = FakeSearch()
    third, _ = run_auto(env, fake=fake3, settings=settings, segments=["family:switch"])
    assert fake3.queries == [] and any("Limite diário" in x for x in third.metrics["limitations"])
    assert radar_service.queries_used_today(env.db) == 3


def test_brave_rate_limit_stops_the_run_without_crashing(env):
    class Limited(FakeSearch):
        def search(self, query, *, count=20):
            self.requests_made += 1
            raise SearchError("rate_limited", "Limite de consultas da Brave Search API atingido (HTTP 429).", 30)
    finished, calls = run_auto(env, fake=Limited())
    assert finished.status == "completed" and finished.metrics["queries"] == 1 and calls == []
    assert any("HTTP 429" in x for x in finished.metrics["limitations"])


# 18-19. Cancelamento e histórico --------------------------------------------------------------------------------------

def test_cancellation_stops_between_queries(env):
    def cancel(provider):
        env.db.execute(update(RadarSearch).values(cancel_requested=True)); env.db.commit()
    fake = FakeSearch(on_search=cancel)
    finished, calls = run_auto(env, fake=fake)
    assert finished.status == "cancelled" and len(fake.queries) == 1 and calls == []


def test_search_history_keeps_query_log_and_old_manual_searches_still_work(env):
    finished, _ = run_auto(env)
    assert finished.metrics["query_log"] and all("segment" in x and "results" in x for x in finished.metrics["query_log"])
    listed = env.web.get("/api/v1/radar/searches").json()["items"]
    assert listed[0]["criteria"]["mode"] == "auto" and listed[0]["metrics"]["phase"] == "done"
    # Modo secundário: pesquisa direcionada a site cadastrado continua igual e não usa os sites descobertos.
    manual = RadarSource(organization_id=env.org.id, name="Loja 2", base_url="https://loja2.com.br/x/", active=True,
                         rate_limit_seconds=0, config={"seed_urls": ["https://loja2.com.br/produto/ark"]})
    env.db.add(manual); env.db.commit()
    search, _ = radar_service.create_search(env.db, env.manager, {"keyword": ""}, [], 5)
    assert search.criteria["source_ids"] == [str(manual.id)]
    done = radar_service.execute_search(env.db, search.id, env.settings.value, provider_factory=crawler([]))
    assert done.status == "completed" and done.metrics["extracted"] == 1


# 20. Interface ---------------------------------------------------------------------------------------------------------

def test_interface_makes_automatic_search_the_main_action():
    environment = Environment(loader=FileSystemLoader("app/templates"), autoescape=select_autoescape(["html"]))
    html = environment.get_template("product_radar.html").render(csrf_token="t")
    assert "Buscar novos produtos automaticamente" in html and "data-radar-auto-dialog" in html
    for label in ("Perfil de mercado", "Pesquisar site específico", "Produtos encontrados", "Oportunidades salvas",
                  "Sites brasileiros descobertos", "Segmentos identificados", "Produtos do nosso catálogo"):
        assert label in html
    assert 'value="relevance"' in html and 'value="sources"' in html


def test_segment_matching_uses_short_labels_whole_catalog_vocabulary_and_never_forces_a_segment():
    from app.services.radar_profile import head_words, match_segment
    profile = SimpleNamespace(data={"segments": [
        {"key": "family:hmi", "label": "IHM", "phrases": ["interface homem maquina", "ihm industrial"], "modifiers": ["tft"]},
        {"key": "cat:placas", "label": "Placas Mãe Industriais", "phrases": ["placa mae industrial"], "modifiers": []}],
        "type_vocabulary": ["ihm", "interface", "inversor", "placa", "mae"]})
    assert head_words("IHM MT8071IP WEG") == ["ihm"]
    assert match_segment({"title": "IHM MT8071IP WEG"}, profile)[0] == "family:hmi"
    assert match_segment({"title": "IHM MT8071IP WEG"}, profile)[2] is True              # vendemos IHM
    key, _, known = match_segment({"title": "INVERSOR DE FREQ CFW100C04P2S220 WEG"}, profile)
    assert key is None and known is True        # inversor existe no catálogo, mesmo fora dos segmentos exibidos
    key, _, known = match_segment({"title": "Transmissor de Pressão EJA-110E - YOKOGAWA"}, profile)
    assert key is None and known is False       # sem aderência: nenhum segmento inventado; categoria nova


def test_profile_refresh_reclassifies_existing_discoveries_without_network(env):
    run_auto(env)
    env.db.execute(update(RadarProduct).values(relevance_score=None, novelty_kind=None)); env.db.commit()
    response = env.web.post("/api/v1/radar/profile/refresh", headers=H)
    assert response.status_code == 200 and response.json()["reranked"]["products"] >= 4
    assert env.db.scalar(select(func.count()).select_from(RadarProduct).where(RadarProduct.relevance_score.is_(None))) == 0


def test_real_world_discovery_noise_is_filtered_and_segments_alternate():
    hits = [SearchHit(url="https://portwell.com.br/produto/webs-7102", segment="family:box_pc", rank=0),
            SearchHit(url="https://www.choice.com.br/produto/botao", segment="family:signaling", rank=1),
            SearchHit(url="https://lista.mercadolivre.com.br/painel-eletrico", segment="cat:paineis", rank=2),
            SearchHit(url="https://loja.com.br/busca?q=painel", segment="cat:paineis", rank=3),
            SearchHit(url="https://minhaloja.net/produto/x", segment="cat:paineis", rank=4)]
    hits += [SearchHit(url=f"https://tc{i}.com.br/produto/{i}", segment="family:current_transformer", rank=5 + i) for i in range(4)]
    hits += [SearchHit(url=f"https://sel{i}.com.br/produto/{i}", segment="family:signaling", rank=20 + i) for i in range(2)]
    batches, dropped = group_candidates(hits, max_per_domain=4, max_domains=10, own_labels=["portwell", "choice"],
                                        excluded_domains=["minhaloja.net"])
    hosts = [b.host for b in batches]
    assert not {"portwell.com.br", "choice.com.br", "lista.mercadolivre.com.br", "loja.com.br", "minhaloja.net"} & set(hosts)
    assert dropped == 5
    segments = [b.hits[0].segment for b in batches[:2]]
    assert set(segments) == {"family:current_transformer", "family:signaling"}     # alterna antes de repetir segmento


def test_own_store_labels_come_from_catalog_sources(env):
    profile = build_profile(env.db, env.org.id)
    assert profile["own_labels"] == ["choice"]       # fonte própria do manifesto; concorrente ("rival") não entra


def test_fixes_from_real_brave_results():
    from app.services.radar_compare import identifier_strength
    from app.services.radar_profile import head_words
    from app.services.radar_search import own_site
    assert head_words("XAPR2502 BOTOEIRA 22MM 2 FUROS METALICA ALUMINIO") == ["botoeira", "furos"][:1] or \
        head_words("XAPR2502 BOTOEIRA 22MM 2 FUROS METALICA ALUMINIO")[0] == "botoeira"
    assert identifier_strength("220VCA") == "" and identifier_strength("15KVA") == "" and identifier_strength("XAPR2502") == "strong"
    assert own_site("www.choice-loja.com.br", ["choice", "portwell"]) and not own_site("lojaeletrica.com.br", ["choice", "portwell"])


# 16. Busca orientada por equivalência e seção "Produtos equivalentes encontrados" ------------------------------------

def test_search_strategy_is_validated_and_recorded(env):
    assert env.web.post("/api/v1/radar/searches", json={"mode": "auto", "strategy": "tudo"}, headers=H).status_code == 422
    plan_id = env.web.post("/api/v1/radar/searches/plan", json={"segments": ["family:switch"], "strategy": "equivalents"},
                           headers=H).json()["plan_id"]
    created = env.web.post("/api/v1/radar/searches", json={"mode": "auto", "strategy": "equivalents",
                                                            "segments": ["family:switch"], "plan_id": plan_id}, headers=H).json()
    assert created["criteria"]["strategy"] == "equivalents"
    config = env.web.get("/api/v1/radar/config").json()
    assert set(config["strategies"]) == {"mixed", "equivalents", "discovery"}
    assert config["equivalence_labels"]["possible"] == "Possível equivalência"


def test_equivalents_section_pairs_found_product_with_our_item(env):
    finished, _ = run_auto(env)
    assert finished.status == "completed"
    product = env.db.scalars(select(RadarProduct)).first()
    ours = env.db.scalars(select(RefinedCatalogItem).where(RefinedCatalogItem.source_id == "choice")).first()
    match = env.db.scalar(select(radar_service.RadarMatch).where(radar_service.RadarMatch.product_id == product.id))
    match.related = [{"item_id": str(ours.item_id), "name": ours.payload["title_original"], "source_id": "choice",
                      "level": "possible_equivalence", "similarity": 1.0, "coverage": 0.4, "attributes": [],
                      "required_missing": ["Processador"]}]
    product.equivalence_level, product.novelty_kind = "possible", "possible_equiv_other_brand"
    env.db.commit()
    data = env.web.get("/api/v1/radar/equivalents").json()
    assert data["counts"]["possible"] == 1 and data["total"] == 1
    entry = data["items"][0]
    assert entry["ours"]["sku"] == ours.payload["sku"] and entry["ours"]["source_name"] == "Choice"
    assert entry["brand_not_sold"] is True and entry["comparison"]["required_missing"] == ["Processador"]
    assert env.web.get("/api/v1/radar/equivalents?level=confirmed").json()["total"] == 0
    assert env.web.get("/api/v1/radar/equivalents?level=qualquer").status_code == 422
    env.holder.user = env.outsider                       # outra organização não vê os pares
    assert env.web.get("/api/v1/radar/equivalents").json()["total"] == 0
