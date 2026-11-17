"""Catálogo completo de fabricantes no Radar (SinceVision, BEA Sensors Asia). Sem rede: sites via httpx.MockTransport."""
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth, require_module_access
from app.models.identity import LoginSession, Organization, User
from app.models.product_radar import RADAR_MODELS, RadarEvidence, RadarProduct, RadarSearch, RadarSource
from app.routers import product_radar
from app.services import radar_service
from app.services.radar_catalogs import crawl_catalog, looks_like_code
from app.services.radar_discovery import ConfiguredSiteProvider
from app.services.security import hash_secret

H = {"X-CSRF-Token": "csrf"}


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):
    return "JSON"


def page(main, crumbs=(), extra_head=""):
    trail = "".join(f'<a href="{href}">{name}</a>' for name, href in (("Front Page", "/"), *crumbs))
    return (f"<html lang='en'><head><meta name='description' content='Descrição oficial da série'>{extra_head}</head><body>"
            f"<nav><a href='/industrial-sensors'>Industrial Sensors</a><a href='/news/press-center'>News</a></nav>"
            f"<main><section class='public-breadcrumb'><div class='c-left'>{trail}</div></section>{main}</main></body></html>")


def model_page(code, rows, crumbs, accessories=()):
    table = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in [("Model", code), *rows])
    acc = "".join(f"<li>{a}</li>" for a in accessories)
    return page(f"<section class='c-product-info1'><div class='c-text-box'><h1>{code}</h1><p>Scanning speed: 2500Hz</p>"
                f"<a>Request a trial</a></div></section><section class='c-product-info2'><table>{table}</table></section>"
                f"<section class='c-product-info3'><h3>Accessories</h3><ul>{acc}</ul></section>"
                f"<section class='c-product-info4'><a href='/industrial-sensors/files/manual.pdf'>Manual PDF</a></section>",
                crumbs + ((code, "javascript:void(0);"),))


CAT = ("Industrial Sensors", "/industrial-sensors")
SUB = ("3D Laser Profiler", "/industrial-sensors/3d-laser-profilers")
SERIES = ("SR Series", "/industrial-sensors/3d-laser-profilers/sr-series")
SV = {
    "/robots.txt": "User-agent: *\nDisallow: /secret\n",
    "/": page("<section class='index-product'><a href='/industrial-sensors'>Industrial</a>"
              "<a href='/scientific-imaging/high-speed-camera'>Cameras</a></section>"),
    "/sitemap.xml": "<urlset><url><loc>https://www.sincevision.com/industrial-sensors/3d-laser-profilers/sr-series/sr5000/sr5320</loc></url>"
                    "<url><loc>https://www.sincevision.com/industrial-sensor/laser-displacement-sensors/sg-series/sg5020</loc></url></urlset>",
    "/industrial-sensors": page("<section class='index-product'><a href='/industrial-sensors/3d-laser-profilers'>3D</a>"
                                "<a href='/industrial-sensors/laser-displacement-sensors/sg-series'>SG</a>"
                                "<a href='/secret/area'>x</a><a href='/industrial-sensors/removed-series'>old</a></section>", (CAT,)),
    "/industrial-sensors/3d-laser-profilers": page("<section class='c-product2-3'><a href='/industrial-sensors/3d-laser-profilers/sr-series'>SR</a>"
                                                   "</section>", (CAT, SUB)),
    "/industrial-sensors/3d-laser-profilers/sr-series": page(
        "<section class='c-product3-1'><a href='/industrial-sensors/3d-laser-profilers/sr-series/sr5000'>SR5000 Series</a></section>"
        "<section class='c-product2-6'><table><tr><td>Model</td><td>Z-axis repeatability (μm)</td><td>Product Status</td><td>Compare</td></tr>"
        "<tr><td><a href='/industrial-sensors/3d-laser-profilers/sr-series/sr5000/sr5320'>SR5320</a></td><td>7.5</td><td>Published</td><td></td></tr>"
        "<tr><td>SR9080</td><td>0.6</td><td>Delisted</td><td></td></tr></table></section>"
        "<section class='c-product2-7'><a href='/lxingxianlan/334'>SCB-HCAM-HR2</a><a href='/tongxunxianlan/349'>Comm</a></section>",
        (CAT, SUB, SERIES)),
    "/industrial-sensors/3d-laser-profilers/sr-series/sr5000": page(
        "<section class='c-product4-1'><a href='/industrial-sensors/3d-laser-profilers/sr-series/sr5000/sr5320'>SR5320</a>"
        "<a href='/industrial-sensors/3d-laser-profilers/sr-series/sr5000/sci00532'>SCI00532</a>"
        "<a href='/industrial-sensors/3d-laser-profilers/sr-series/sr5000/pair'>pair</a></section>",
        (CAT, SUB, SERIES, ("SR5000 Series", "/industrial-sensors/3d-laser-profilers/sr-series/sr5000"))),
    "/industrial-sensors/3d-laser-profilers/sr-series/sr5000/sr5320": model_page(
        "SR5320", [("Reference distance (CD)", "500 mm"), ("Operating voltage", "24VDC±10%")],
        (CAT, SUB, SERIES, ("SR5000 Series", "/x")), accessories=("SR7001 controller",)),
    "/industrial-sensors/3d-laser-profilers/sr-series/sr5000/sci00532": model_page(
        "SCI00532", [("Measuring range", "±0.3 mm")], (CAT, SUB, SERIES)),
    "/industrial-sensors/3d-laser-profilers/sr-series/sr5000/pair": page(
        "<section class='c-product-info1'><h1>SG5020 / SG5025</h1></section><section class='c-product-info2'><table>"
        "<tr><td>Model</td><td>SG5020</td><td>SG5025</td></tr><tr><td>Spot</td><td>Φ45μm</td><td>45*400μm</td></tr></table></section>",
        (CAT, SUB, SERIES)),
    "/industrial-sensors/laser-displacement-sensors/sg-series": page(
        "<section class='c-product4-1'><a href='/industrial-sensor/laser-displacement-sensors/sg-series/sg5020'>SG5020</a></section>", (CAT,)),
    "/industrial-sensor/laser-displacement-sensors/sg-series/sg5020": model_page(
        "SG5020", [("Repeatability", "0.02 μm"), ("Light source", "Red"), ("Laser", "Class 2"), ("Spot", "Φ45μm")], (CAT,)),
    "/scientific-imaging/high-speed-camera": page("<section class='c-product4-1'></section>", (("Scientific Imaging", "/scientific-imaging"),)),
    "/tongxunxianlan/349": page("<section class='c-product-info1'><h1>Communication cable</h1></section><section class='c-product-info2'>"
                                "<table><tr><td>Model</td><td>Product Specifications</td></tr><tr><td>Name</td>"
                                "<td>SCB-NET-CAT7-2m/SCB-NET-CAT7-5m</td></tr><tr><td>Service life</td><td>10 million</td></tr></table></section>",
                                (("Product Accessories", "javascript:void(0);"), ("Cables", "/x"))),
    "/lxingxianlan/334": model_page("SCB-HCAM-HR2", [("Compatible model", "SR5000/SR9000"), ("1-meter cable", "/"),
                                                     ("3-meter cable", "SCB-HCAM-HR2-3m")],
                                    (("Product Accessories", "javascript:void(0);"), ("SR Series Cables", "/x"))),
}

PRODUCT_LIST = ("<html><body><div class='site'><section>{cards}</section>{more}</div></body></html>")


def card(name, slug, kind="product", tags=("Laser",)):
    tag = "".join(f"<div class='cta-product__tag'>{t}</div>" for t in tags)
    return (f"<section class='cta-product'><strong class='h4'>{name}</strong><div class='cta-product__subtitle'>sub</div>{tag}"
            f"<a href='https://asia.beasensors.com/en/{kind}/{slug}/'>Learn more</a></section>")


def bea_product(name, extra_links=""):
    return (f"<html lang='en-GB'><head><link rel='alternate' hreflang='zh' href='https://asia.beasensors.com/zh/product/{name.lower()}/'>"
            f"<meta name='description' content='meta {name}'></head><body><div class='site'><div class='site-content'>"
            f"<div class='header-products'><h1 class='header-products__display__name__title'>{name}</h1>"
            f"<p class='header-products__display__name__subtitle'>Opening sensor</p>"
            f"<div class='header-products__display__name__extras-infos'><span class='header-products__display__name__extras-infos__label'>Technology:</span> Radar &amp; Active Infrared</div></div>"
            f"<div class='product-description__content__text'>Long description of {name}.</div>"
            f"<ul><li class='product-features__item'><h3>Compact</h3>Compact design</li></ul>"
            f"<div class='related-applications__list'><div><span>Pedestrian Entrance Sensors</span>\n<span>Sliding doors</span><a>Learn more</a></div></div>"
            f"<a href='https://asia.beasensors.com/en/product/{name.lower()}/downloads/'>Downloads</a>{extra_links}</div></div></body></html>")


BEA = {
    "/robots.txt": "User-agent: *\nDisallow: /wp-admin/\n",
    "/en/products/": PRODUCT_LIST.format(cards=card("IXIO-D", "ixio-d") + card("LZR®-P220", "lzr-p220"),
                                         more="<div class='load-more'><a class='cta--highlighted--load-more' href=' https://asia.beasensors.com/en/products/page/2/'>Load more</a></div>"),
    "/en/products/page/2/": PRODUCT_LIST.format(cards=card("EAGLE", "eagle") + card("IXIO-D", "ixio-d"),
                                                more="<a class='cta--highlighted--load-more' href='https://asia.beasensors.com/en/products/page/3/'>Load more</a>"),
    "/en/products/page/3/": PRODUCT_LIST.format(cards="", more=""),
    "/en/products/?accessories=yes": PRODUCT_LIST.format(cards=card("IXIO-D", "ixio-d") + card("MSA - EN", "msa-en", "accessory", ()), more=""),
    "/product-sitemap.xml": "<urlset><url><loc>https://asia.beasensors.com/en/product/ixio-d/</loc></url>"
                            "<url><loc>https://asia.beasensors.com/en/product/hidden-one/</loc></url>"
                            "<url><loc>https://asia.beasensors.com/zh/product/ixio-d/</loc></url>"
                            "<url><loc>https://asia.beasensors.com/zh/product/only-zh/</loc></url></urlset>",
    "/accessory-sitemap.xml": "<urlset></urlset>",
    "/en/product/ixio-d/": bea_product("IXIO-D"),
    "/en/product/ixio-d/specs/": "<html><body><table><tr><td>Supply voltage</td><td>12 V - 24 V AC</td></tr>"
                                  "<tr><td>Mounting height</td><td>2 m to 3.5 m</td></tr></table></body></html>",
    "/en/product/ixio-d/versions-accessories/": (
        "<html><body><div class='product-versions__item'><div class='product-versions__item__title'>IXIO-DT1</div>"
        "<div class='product-versions__item__description'>Sliding door sensor</div><div class='product-versions__item__version'></div></div>"
        "<div class='product-versions__item'><div class='product-versions__item__title'>IXIO-D</div>"
        "<div class='product-versions__item__description'>same</div></div>"
        "<a href='https://asia.beasensors.com/en/accessory/msa-en/'>MSA</a></body></html>"),
    "/en/product/lzr-p220/": bea_product("LZR®-P220"),
    "/en/product/eagle/": bea_product("EAGLE"),
    "/en/product/hidden-one/": bea_product("HIDDEN-ONE 2"),
    "/zh/product/only-zh/": bea_product("ONLYZH-1"),
    "/en/accessory/msa-en/": ("<html><body><div class='site-content'><h1 class='header-products__display__name__title'>MSA - EN</h1>"
                              "<p class='header-products__display__name__subtitle'>Socket Accessory</p>"
                              "<div class='product-title__description'><p>MATRIX socket accessory</p></div>"
                              "<a class='product-accessories__item'><span>MATRIX</span>\n<span>Induction loop controller</span></a></div></body></html>"),
}


def transport(pages, host, calls, failures=None):
    failures = dict(failures or {})

    def handler(request):
        calls.append(str(request.url))
        assert request.url.host == host, "saiu do domínio do fabricante"
        key = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        if failures.get(key):
            failures[key] -= 1
            return httpx.Response(503)
        body = pages.get(key)
        if body is None:
            return httpx.Response(404, text="")
        return httpx.Response(200, text=body, headers={"content-type": "text/html; charset=utf-8"})
    return httpx.MockTransport(handler)


def provider(pages, host, calls, failures=None, settings=None):
    return ConfiguredSiteProvider(settings or Settings(_env_file=None), transport=transport(pages, host, calls, failures),
                                  guard=lambda u: u, sleeper=lambda _: None)


def source(code, base, name):
    return SimpleNamespace(name=name, base_url=base, rate_limit_seconds=0, config={"catalog_adapter": code})


def sincevision(calls=None, failures=None):
    calls = [] if calls is None else calls
    return provider(SV, "www.sincevision.com", calls, failures).discover(
        source("sincevision", "https://www.sincevision.com/", "SinceVision"), {"full_catalog": True}, 3000), calls


def bea(calls=None):
    calls = [] if calls is None else calls
    return provider(BEA, "asia.beasensors.com", calls).discover(
        source("beasensors-asia", "https://asia.beasensors.com/", "BEA Sensors Asia"), {"full_catalog": True}, 3000), calls


def by_code(result):
    return {p["part_number"] or p["model"]: p for p in result.products}


def test_sincevision_walks_categories_series_and_model_pages():
    result, calls = sincevision()
    products = by_code(result)
    assert {"SR5320", "SCI00532", "SG5020", "SG5025", "SR9080", "SCB-HCAM-HR2", "SCB-HCAM-HR2-3m"} <= set(products)
    sr = products["SR5320"]
    assert sr["manufacturer"] == "SinceVision" and sr["brand"] == "SinceVision"
    assert sr["category"] == "Industrial Sensors / 3D Laser Profiler / SR Series / SR5000 Series"
    assert sr["specifications"]["Reference distance (CD)"] == "500 mm"
    assert sr["specifications"]["Acessórios compatíveis"] == "SR7001 controller"
    assert sr["description"] == "Descrição oficial da série" and sr["image_url"] == ""
    assert sr["catalog"]["features"] == ["Scanning speed: 2500Hz"]
    assert products["SCI00532"]["part_number"] == "SCI00532"               # zeros preservados
    assert not any(".pdf" in url or "/secret" in url or "/news" in url for url in calls)  # sem arquivos, robots e fora do catálogo
    assert result.catalog["ignorados"]["arquivo_nao_baixado"] >= 1


def test_sincevision_splits_multi_model_tables_and_keeps_table_only_models():
    result, _ = sincevision()
    products = by_code(result)
    assert products["SG5025"]["specifications"]["Spot"] == "45*400μm" and products["SG5025"]["shared_page"]
    delisted = products["SR9080"]                                       # só aparece na tabela comparativa da série
    assert delisted["specifications"]["Product Status"] == "Delisted"
    assert delisted["source_url"].endswith("/sr-series") and delisted["catalog"]["source_data"]["linha"][0] == "SR9080"
    assert products["SCB-HCAM-HR2-3m"]["catalog"]["record_type"] == "variante"
    assert products["SCB-HCAM-HR2"]["catalog"]["record_type"] == "acessorio"


def test_sincevision_same_model_on_two_paths_is_one_product():
    result, _ = sincevision()
    assert sum(1 for p in result.products if p["part_number"] == "SG5020") == 1
    assert result.catalog["duplicidades_descartadas"] >= 1                # SG5020 também está na tabela de SG5020/SG5025
    assert result.catalog["produtos_unicos"] == len(result.products)


def test_retry_recovers_transient_errors_and_reports_permanent_ones():
    result, calls = sincevision(failures={"/industrial-sensors": 1})
    assert calls.count("https://www.sincevision.com/industrial-sensors") == 2 and "SR5320" in by_code(result)
    missing = "https://www.sincevision.com/industrial-sensors/removed-series"
    assert calls.count(missing) == 1                                        # 404 é registrado, nunca repetido
    assert {"url": missing, "error": "HTTP 404"} in result.errors
    assert all(calls.count(url) <= 3 for url in set(calls))


def test_bea_paginates_listing_and_accessories_without_duplicates():
    result, calls = bea()
    products = by_code(result)
    assert sum("/en/products/page/" in c for c in calls) == 2              # page/2 e page/3 (vazia encerra a paginação)
    assert {"IXIO-D", "LZR®-P220", "EAGLE", "MSA", "IXIO-DT1"} <= set(products)
    assert sum(1 for p in result.products if p["model"] == "IXIO-D") == 1  # na listagem de produtos e de acessórios
    assert not any("/downloads/" in c or "/wp-admin/" in c for c in calls)


def test_bea_versions_only_when_identified_and_product_data():
    result, _ = bea()
    products = by_code(result)
    family = products["IXIO-D"]
    assert family["part_number"] == "" and family["catalog"]["record_type"] == "familia"   # família com versões não vira modelo
    assert family["specifications"]["Supply voltage"] == "12 V - 24 V AC"
    assert family["category"] == "Pedestrian Entrance Sensors / Sliding doors"
    assert family["catalog"]["technologies"] == ["Radar & Active Infrared"]
    assert family["description"] == "Long description of IXIO-D."
    version = products["IXIO-DT1"]
    assert version["part_number"] == "IXIO-DT1" and version["catalog"]["record_type"] == "versao"
    assert version["specifications"]["Versão de"] == "IXIO-D"
    assert not any(p["model"] == "IXIO-D" and p["catalog"]["record_type"] == "versao" for p in result.products)
    single = products["LZR®-P220"]
    assert single["part_number"] == "LZR®-P220" and single["catalog"]["record_type"] == "modelo"
    accessory = products["MSA"]
    assert accessory["catalog"]["record_type"] == "acessorio" and accessory["catalog"]["source_data"]["titulo_original"] == "MSA - EN"


def test_bea_covers_sitemap_only_and_local_language_only_products():
    result, _ = bea()
    products = by_code(result)
    assert "HIDDEN-ONE 2" in products                                       # no sitemap, fora da listagem
    assert products["ONLYZH-1"]["language"] == "zh"                         # só em chinês, sem par em inglês (hreflang)
    coverage = result.catalog["cobertura"]
    assert coverage["zh_ja_cobertas_por_hreflang"] == 1 and coverage["zh_ja_somente_idioma_local"] == 1


def test_code_detection_never_invents_codes():
    assert looks_like_code("SR5320") and looks_like_code("IXIO-DT3") and looks_like_code("SCI00532")
    assert not looks_like_code("LZR®-FLATSCAN SW left") and not looks_like_code("Socket Accessory")
    assert not looks_like_code("3-meter cable") and not looks_like_code("Weight(including 2m cable)g") and looks_like_code("Solis B0555")


def test_cable_family_pages_list_each_code_and_spec_tables_are_not_comparisons():
    result, _ = sincevision()
    products = by_code(result)
    assert {"SCB-NET-CAT7-2m", "SCB-NET-CAT7-5m"} <= set(products)
    assert products["SCB-NET-CAT7-5m"]["specifications"]["Família"] == "Communication cable"
    assert "Communication cable" not in products and "1-meter cable" not in products and "3-meter cable" not in products


def test_robots_unreachable_stops_catalog():
    pages = {k: v for k, v in SV.items() if k != "/robots.txt"}
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/robots.txt": return httpx.Response(500)
        return httpx.Response(200, text=pages.get(request.url.path, ""))
    result = ConfiguredSiteProvider(Settings(_env_file=None), transport=httpx.MockTransport(handler), guard=lambda u: u,
                                    sleeper=lambda _: None).discover(source("sincevision", "https://www.sincevision.com/", "SinceVision"),
                                                                     {"full_catalog": True}, 100)
    assert result.products == [] and calls == ["https://www.sincevision.com/robots.txt"]


# --------------------------------------------------------------------------------------------- integração com o PRM
@pytest.fixture
def radar_api():
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (Organization.__table__, User.__table__, LoginSession.__table__, *(m.__table__ for m in RADAR_MODELS)):
        table.create(engine)
    db = Session(engine)
    org = Organization(name="PRM"); db.add(org); db.flush()
    user = User(organization_id=org.id, name="Gestor", email="g@prm.test", password_hash="x", role="gestor", active=True)
    db.add(user); db.commit()
    app = FastAPI(); app.include_router(product_radar.router, dependencies=[Depends(require_module_access)])
    auth = SimpleNamespace(user=user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_current_auth] = lambda: auth
    app.dependency_overrides[get_db_session] = lambda: db
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    yield SimpleNamespace(db=db, web=TestClient(app), user=user, org=org)
    db.close(); engine.dispose()


def test_manufacturers_are_listed_and_enabled_as_radar_sources(radar_api):
    web = radar_api.web
    listing = web.get("/api/v1/radar/manufacturers").json()
    assert {x["code"] for x in listing["items"]} == {"sincevision", "beasensors-asia"} and listing["max_products"] >= 1000
    created = web.post("/api/v1/radar/manufacturers/sincevision/source", headers=H).json()
    assert created["config"]["catalog_adapter"] == "sincevision" and created["base_url"].startswith("https://www.sincevision.com")
    again = web.post("/api/v1/radar/manufacturers/sincevision/source", headers=H).json()
    assert again["id"] == created["id"]                                       # não duplica a fonte
    body = {"name": "SinceVision", "base_url": created["base_url"], "region": "Global", "active": True, "rate_limit_seconds": 3,
            "seed_urls": [], "sitemap_url": ""}
    assert web.put(f"/api/v1/radar/sources/{created['id']}", json=body, headers=H).json()["config"]["catalog_adapter"] == "sincevision"
    assert web.post("/api/v1/radar/manufacturers/nao-existe/source", headers=H).status_code == 404


def test_full_catalog_search_persists_every_model_and_reruns_without_duplicates(radar_api, monkeypatch):
    web, db = radar_api.web, radar_api.db
    monkeypatch.setattr(radar_service, "catalog_candidates", lambda *_: [])
    sv = web.post("/api/v1/radar/manufacturers/sincevision/source", headers=H).json()
    db.add(RadarSource(organization_id=radar_api.org.id, name="Loja", base_url="https://loja.example/", config={}))
    db.commit()
    assert web.post("/api/v1/radar/searches", json={"mode": "sites", "full_catalog": True}, headers=H).status_code == 422
    other = db.scalar(select(RadarSource).where(RadarSource.name == "Loja"))
    assert web.post("/api/v1/radar/searches", json={"mode": "sites", "full_catalog": True, "source_ids": [str(other.id)]},
                    headers=H).status_code == 422
    factory = lambda: provider(SV, "www.sincevision.com", [])
    first = web.post("/api/v1/radar/searches", json={"mode": "sites", "full_catalog": True, "source_ids": [sv["id"]]}, headers=H).json()
    assert first["max_products"] == Settings(_env_file=None).radar_catalog_max_products
    done = radar_service.execute_search(db, uuid.UUID(first["id"]), Settings(_env_file=None), provider_factory=factory)
    assert done.status == "completed", done.error
    stored = {p.part_number or p.model: p for p in db.scalars(select(RadarProduct))}
    assert {"SR5320", "SCI00532", "SG5020", "SG5025", "SR9080", "SCB-HCAM-HR2-3m"} <= set(stored)
    shared = [p for p in stored.values() if p.source_url.endswith("/sr5000/pair")]
    assert {p.part_number for p in shared} == {"SG5025"} and stored["SG5025"].id != stored["SG5020"].id  # página com 2 modelos
    assert stored["SR5320"].manufacturer == "SinceVision" and stored["SR5320"].image_url == ""
    catalog = done.metrics["catalog"]["SinceVision"]
    assert catalog["produtos_unicos"] == len(stored) and done.metrics["products"] == len(stored)
    evidence = db.scalar(select(RadarEvidence).where(RadarEvidence.product_id == stored["SR9080"].id))
    assert evidence.payload["catalog"]["source_data"]["linha"][0] == "SR9080"   # dados de origem preservados
    count = db.scalar(select(func.count()).select_from(RadarProduct))
    second = web.post("/api/v1/radar/searches", json={"mode": "sites", "full_catalog": True, "source_ids": [sv["id"]]}, headers=H).json()
    radar_service.execute_search(db, uuid.UUID(second["id"]), Settings(_env_file=None), provider_factory=factory)
    assert db.scalar(select(func.count()).select_from(RadarProduct)) == count  # nova coleta não duplica
    scoped = web.get("/api/v1/radar/products", params={"search_id": second["id"], "page_size": 100}).json()
    assert scoped["total"] == count
    assert "SR5320" in web.get("/api/v1/radar/export.csv", params={"search_id": second["id"]}).text
    assert web.get("/api/v1/radar/products", params={"q": "SCI00532"}).json()["total"] == 1


def test_generic_site_search_does_not_pull_whole_catalogs(radar_api):
    web, db = radar_api.web, radar_api.db
    web.post("/api/v1/radar/manufacturers/beasensors-asia/source", headers=H)
    db.add(RadarSource(organization_id=radar_api.org.id, name="Loja", base_url="https://loja.example/", config={})); db.commit()
    search = web.post("/api/v1/radar/searches", json={"mode": "sites", "keyword": "sensor"}, headers=H).json()
    ids = search["criteria"]["source_ids"]
    names = {s.name for s in db.scalars(select(RadarSource).where(RadarSource.id.in_([__import__("uuid").UUID(x) for x in ids])))}
    assert names == {"Loja"}
