"""Web scraping além do HTML de página de produto: cartões em listagens (Neoyama), API de site montado no navegador
(Trelin, Nuxt), WooCommerce Store API e as travas de segurança (só leitura, só o mesmo domínio)."""
import json
from types import SimpleNamespace

import httpx

from app.config import Settings
from app.services.radar_api import api_candidates, record_product, records_in, registrable, same_domain
from app.services.radar_cards import listing_cards
from app.services.radar_discovery import ConfiguredSiteProvider
from app.services.radar_extract import canonical_key

CARD = ('<div class="elementor-cta__content"><h2 class="elementor-cta__title">{title}</h2>'
        '<div class="elementor-cta__description">{lines}</div><a href="/x.pdf">Download</a></div>')


def neoyama_like(cards):
    body = "".join(CARD.format(title=t, lines=l) for t, l in cards)
    return (f'<html><head><title>Fontes Chaveadas – Neoyama</title></head><body class="page wp-custom-logo menu-x">'
            f'<nav class="menu"><h2>Menu</h2></nav><h1>Fontes Chaveadas</h1>{body}<footer><h2>Fale Conosco</h2></footer></body></html>')


def test_listing_cards_become_products_with_specs_brand_and_category():
    page = neoyama_like([("MS-36-12", "Tensão saída: 12,00 Vdc<br>Corrente: 3A<br>Potência: 36W<br>Marca: Andeli"),
                         ("NI-3035-IE", "Tela: 4.3” Resolução: 320x240"),
                         ("PANASONIC CX-421-P", "Alimentação: 12-24 Vdc<br>Alcance: 300mm"),
                         ("KIT NEO-86CM120", "Torque: 12 N.m"),
                         ("Kit 1.3N.m - 400w", "Tensão: 400W<br>Torque: 1.3N.m")])
    products = listing_cards("https://neoyama.com.br/d/produtos/fontes-chaveadas/", page, "Neoyama", "Fontes Chaveadas – Neoyama")
    by_model = {p["model"]: p for p in products}
    assert set(by_model) == {"MS-36-12", "NI-3035-IE", "PANASONIC CX-421-P", "KIT NEO-86CM120", "Kit 1.3N.m - 400w"}
    first = by_model["MS-36-12"]
    assert first["part_number"] == "MS-36-12" and first["brand"] == "Andeli" and first["category"] == "Fontes Chaveadas"
    assert first["specifications"] == {"Tensão saída": "12,00 Vdc", "Corrente": "3A", "Potência": "36W", "Marca": "Andeli"}
    assert by_model["NI-3035-IE"]["specifications"] == {"Tela": "4.3”", "Resolução": "320x240"}   # dois pares na mesma linha
    assert by_model["PANASONIC CX-421-P"]["brand"] == "PANASONIC" and by_model["PANASONIC CX-421-P"]["part_number"] == "CX-421-P"
    assert by_model["KIT NEO-86CM120"]["part_number"] == "" and by_model["KIT NEO-86CM120"]["brand"] == ""   # kit != motor
    assert by_model["Kit 1.3N.m - 400w"]["part_number"] == ""                                               # grandezas
    assert all(p["shared_page"] for p in products)
    # Mesma URL, produtos diferentes: identidades diferentes (nada se funde pela URL da listagem).
    assert len({canonical_key(p) for p in products}) == len(products)


def test_a_normal_product_page_is_not_a_listing():
    page = neoyama_like([("MS-36-12", "Tensão saída: 12,00 Vdc<br>Corrente: 3A")])
    assert listing_cards("https://loja.example/produto/ms-36-12", page, "Loja") == []


def test_spa_api_discovery_reads_only_same_domain_read_endpoints():
    scripts = ['const t=T().public.apiBase||"https://api.trelin.cn";function q(t){return e("/product/getProduct",t)}'
               'function G(t){return e("/product/submitSample",t)}function R(t){return e("/product/getCategory",t)}'
               'const x="https://hm.baidu.com/hm.js";const y={apiBase:"https://evil.example/api"};function D(t){return e("/user/deleteProduct",t)}']
    bases, paths = api_candidates(scripts, "", "https://en.trelin.cn/")
    assert bases == ["https://api.trelin.cn"]
    assert paths[0] == "/product/getProduct" and "/product/submitSample" not in paths and "/user/deleteProduct" not in paths
    assert registrable("en.trelin.cn") == "trelin.cn" and registrable("loja.neoyama.com.br") == "neoyama.com.br"
    assert same_domain("https://api.trelin.cn/x", "https://en.trelin.cn/") and not same_domain("https://trelin.cn.evil.io/", "https://en.trelin.cn/")
    # Hospedagem compartilhada, sufixo público desconhecido e IP: o escopo não se alarga para o "domínio pai".
    assert not same_domain("https://vitima.github.io/api", "https://concorrente.github.io/")
    assert not same_domain("https://outro.co.xx/api", "https://loja.co.xx/") and registrable("10.0.0.5") == "10.0.0.5"


def test_api_records_are_mapped_to_products():
    payload = {"code": 200, "data": {"list": [
        {"product_id": "1", "name": "WMR系列", "code": "WMR-120-12", "category_one": "导轨型", "power": 120,
         "output_voltage_min": "12", "certs": ["CB", "CE"], "img": "/a.png", "create_time": "2026-11-19", "status": 1},
        {"product_id": "2", "name": "WMR系列", "code": "WMR-60-24", "power": 60}], "total": 2}}
    records = records_in(payload)
    assert len(records) == 2
    product = record_product(records[0], page_url="https://en.trelin.cn/", source_company="Trelin", site_brand="Trelin")
    assert product["part_number"] == "WMR-120-12" and product["title"] == "WMR系列 WMR-120-12" and product["brand"] == "Trelin"
    assert product["specifications"] == {"Power": "120", "Output voltage min": "12", "Certs": "CB, CE"}   # sem id, imagem, datas


def _provider(handler):
    settings = Settings(_env_file=None, radar_fetch_timeout_seconds=5)
    return ConfiguredSiteProvider(settings, transport=httpx.MockTransport(handler), guard=lambda u: u, sleeper=lambda _: None)


def test_full_collection_uses_the_site_api_when_the_html_has_no_products():
    calls = []
    rows = [{"name": f"Série {i // 100}", "code": f"TR-{i:04d}-24", "power": i} for i in range(150)]

    def handler(request):
        calls.append((request.method, request.url.host, request.url.path))
        if request.url.host == "api.trelin.cn":
            if request.url.path == "/robots.txt": return httpx.Response(404)
            if request.url.path == "/product/getProduct" and request.method == "POST":
                body = json.loads(request.content)
                page, size = body["page"], body["pageSize"]
                return httpx.Response(200, json={"code": 200, "data": {"list": rows[(page - 1) * size: page * size]}})
            return httpx.Response(405, json={"msg": "method"})
        if request.url.path == "/robots.txt": return httpx.Response(200, text="User-agent: *\nAllow: /")
        if request.url.path == "/":
            return httpx.Response(200, text='<html><script>window.__NUXT__={config:{public:{apiBase:"https://api.trelin.cn"}}}'
                                            '</script><script type="module" src="/_nuxt/entry.js"></script>No Data</html>',
                                  headers={"content-type": "text/html"})
        if request.url.path == "/_nuxt/entry.js":
            return httpx.Response(200, text='import("./DBV.js");', headers={"content-type": "text/javascript"})
        if request.url.path == "/_nuxt/DBV.js":
            return httpx.Response(200, text='function q(t){return post("/product/getProduct",t)}'
                                            'function G(t){return post("/product/submitSample",t)}',
                                  headers={"content-type": "text/javascript"})
        return httpx.Response(404)

    source = SimpleNamespace(base_url="https://en.trelin.cn/", name="Trelin", config={}, rate_limit_seconds=0)
    result = _provider(handler).discover(source, {"full_site": True}, 20000)
    assert len(result.products) == 150 and result.products[0]["part_number"] == "TR-0000-24"
    assert any("API do site encontrada" in n for n in result.notes)
    assert not any("submitSample" in path for _, _, path in calls)                 # nunca chama escrita
    assert all(host in {"en.trelin.cn", "api.trelin.cn"} for _, host, _ in calls)  # só o mesmo domínio


def test_woocommerce_store_api_lists_the_whole_store():
    def handler(request):
        if request.url.path == "/robots.txt": return httpx.Response(200, text="User-agent: *\nAllow: /")
        if request.url.path == "/":
            return httpx.Response(200, text='<html><link rel="https://api.w.org/" href="https://loja.example/wp-json/">'
                                            '<body class="woocommerce">Loja</body></html>', headers={"content-type": "text/html"})
        if request.url.path == "/wp-json/wc/store/v1/products":
            page = int(request.url.params["page"])
            items = [{"name": "Fonte 24V 5A", "sku": "FT-2405", "permalink": "https://loja.example/produto/ft-2405",
                      "description": "<p>Fonte chaveada</p>", "categories": [{"name": "Fontes"}],
                      "attributes": [{"name": "Tensão", "terms": [{"name": "24 V"}]}],
                      "prices": {"price": "15990", "currency_minor_unit": 2, "currency_code": "BRL"}}] if page == 1 else []
            return httpx.Response(200, json=items)
        return httpx.Response(404)

    source = SimpleNamespace(base_url="https://loja.example/", name="Loja", config={}, rate_limit_seconds=0)
    result = _provider(handler).discover(source, {"full_site": True}, 20000)
    product = result.products[0]
    assert product["part_number"] == "FT-2405" and product["price"] == 159.9 and product["category"] == "Fontes"
    assert product["specifications"] == {"Tensão": "24 V"} and product["source_url"] == "https://loja.example/produto/ft-2405"


def test_api_product_links_outside_the_site_are_not_trusted():
    from app.services.radar_api import _own_url
    assert _own_url("https://golpe.example/p", "https://loja.example/") == "https://loja.example/"
    assert _own_url("/produto/x", "https://loja.example/") == "https://loja.example/produto/x"


def test_huge_listing_stays_cheap():
    import time
    page = neoyama_like([(f"AB-{i:05d}", "Tensão: 24 V<br>Corrente: 2 A") for i in range(3000)])
    started = time.monotonic()
    products = listing_cards("https://loja.example/produtos/fontes/", page, "Loja", "Fontes")
    assert 0 < len(products) <= 500 and time.monotonic() - started < 15
