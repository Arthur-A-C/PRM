"""Coleta mais completa: ficha técnica do HTML (tabelas, listas, linhas de div como no site da CIMON), código do modelo
pela URL, marca pelo nome do site, categoria pela trilha/URL, descrição inteira e páginas de série que não são produto."""
from app.services.radar_extract import extract_product
from app.services.radar_page_specs import html_breadcrumb, html_specifications

ROW = '<div class="ProductPageTemplate__row"><span class="label">{}</span><div class="value">{}</div></div>'


def cimon_like_page(code="CM-eXT2-07-C-DF", title="7-inch eXT2 Series Xpanel Standard HMI - CIMON"):
    rows = "".join(ROW.format(k, v) for k, v in (("LCD Size", "7 inch Wide TFT Color"), ("Memory", "2 GB LPDDR4"),
                                                  ("Rated Voltage", "24 VDC, Class 2"), ("Weight", "510 g (1.12 lbs)")))
    cards = "".join(f'<div class="ProductFilter-module__card"><p>{c}</p><p>15.6" Display, 2x Ethernet</p></div>'
                    for c in ("CM-eXT2-15W-C-DF", "CM-eXT2-12W-C-DF"))
    return f"""<html lang="en"><head><title>{title}</title><meta property="og:title" content="{title}">
    <meta name="description" content="7-inch Standard HMI with capacitive touch display."></head><body>
    <nav class="site-nav"><a href="/products/hmi/ext2">HMI</a><div><span>Menu</span><span>Produtos</span></div></nav>
    <h1>HMI</h1><p>Model {code}</p>
    <div class="specs"><div class="header"><p>Functional</p><div class="content">{rows}</div></div></div>
    <div class="resources"><div><span>Manual</span><a href="/docs/manual.pdf">Download</a></div></div>
    <section class="ProductFilter-module__list">{cards}</section>
    <footer class="site-footer"><div><span>Phone</span><span>+1 555</span></div></footer></body></html>"""


def test_div_rows_tables_definition_lists_and_colon_items_become_specifications():
    specs = html_specifications(cimon_like_page())
    assert specs == {"LCD Size": "7 inch Wide TFT Color", "Memory": "2 GB LPDDR4", "Rated Voltage": "24 VDC, Class 2",
                     "Weight": "510 g (1.12 lbs)"}          # sem cartões de outros modelos, downloads, menu ou rodapé
    other = html_specifications("""<table><tr><th>Tensão</th><td>24 VCC</td></tr><tr><td>Corrente</td><td>2 A</td></tr>
        <tr><td>Manual</td><td><a href="/m.pdf">PDF</a></td></tr></table>
        <dl><dt>Grau de proteção</dt><dd>IP67</dd></dl><ul><li>Peso: 300 g</li><li>Texto livre sem rótulo</li></ul>""")
    assert other == {"Tensão": "24 VCC", "Corrente": "2 A", "Grau de proteção": "IP67", "Peso": "300 g"}


def test_manufacturer_page_gets_model_code_brand_category_and_all_specs():
    url = "https://www.cimon.com/products/hmi/ext2/CM-eXT2-07-C-DF"
    product = extract_product(url, cimon_like_page(), "Cimon")
    assert product["part_number"] == "CM-eXT2-07-C-DF" and product["brand"] == "CIMON" and product["brand_source"] == "site"
    assert product["title"] == "7-inch eXT2 Series Xpanel Standard HMI" and product["category"] == "hmi > ext2"
    assert product["specifications"]["Memory"] == "2 GB LPDDR4" and len(product["specifications"]) == 4


def test_site_name_only_title_falls_back_to_page_title():
    page = cimon_like_page().replace('content="7-inch eXT2 Series Xpanel Standard HMI - CIMON"', 'content="CIMON"')
    product = extract_product("https://www.cimon.com/products/hmi/ext2/CM-eXT2-07-C-DF", page, "Cimon")
    assert product["title"] == "7-inch eXT2 Series Xpanel Standard HMI" and product["brand"] == "CIMON"


def test_series_page_that_lists_models_is_not_a_product():
    links = "".join(f'<a href="/products/hmi/ext2/CM-eXT2-{n}-C-DF">{n}</a>' for n in ("07", "10W", "12W", "15W"))
    page = f"<html><head><title>HMI Panels - CIMON</title></head><body><h1>HMI</h1>{links}" \
           f"<div><span>Brightness</span><span>1200 nit</span></div></body></html>"
    assert extract_product("https://www.cimon.com/products/hmi/ext2", page, "Cimon") is None


def test_long_description_is_kept_whole():
    text = "Controlador lógico programável. " * 400          # ~12.800 caracteres
    page = f'<html><head><title>CLP X100</title><meta name="description" content="{text}"></head><body>' \
           f'<script type="application/ld+json">{{"@type":"Product","name":"CLP X100","sku":"X100-AB","description":"curta"}}</script></body></html>'
    product = extract_product("https://loja.example/produto/x100", page, "Loja")
    assert len(product["description"]) > 12000 and not product["description"].endswith("…")


def test_title_slug_is_not_taken_as_model_code():
    page = '<html><head><title>EM123 8DI Relay</title></head><body><p>em123-8di-24v-8do-relay</p>' \
           '<table><tr><th>Inputs</th><td>8</td></tr></table></body></html>'
    product = extract_product("https://shop.example/products/em123-8di-24v-8do-relay", page, "Shop")
    assert product["part_number"] != "em123-8di-24v-8do-relay"


def test_breadcrumb_is_read_from_the_page():
    page = '<nav aria-label="breadcrumb"><ol><li><a href="/">Home</a></li><li><a href="/clp">CLPs</a></li>' \
           '<li><span>Compactos</span></li></ol></nav>'
    assert html_breadcrumb(page) == ["Home", "CLPs", "Compactos"]


def test_hostile_deep_or_huge_html_does_not_break_the_collection():
    import time
    deep = "<div>" * 5000 + "<span>Tensão</span><span>24 V</span>" + "</div>" * 5000
    wide = "<div>" + "<p><span>Rótulo</span><span>Valor</span></p>" * 40000 + "</div>"
    started = time.monotonic()
    assert isinstance(html_specifications(deep), dict) and isinstance(html_specifications(wide), dict)
    assert html_breadcrumb(deep) == []
    extract_product("https://loja.example/produto/x", deep, "Loja")   # não levanta exceção
    assert time.monotonic() - started < 20
