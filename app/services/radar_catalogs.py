"""Coleta do catálogo público COMPLETO de fabricantes no Radar de Produtos (fontes do tipo "catálogo de fabricante").

Cada fabricante tem um adaptador que conhece a navegação do próprio site (categorias, séries, paginação, páginas de
modelo e tabelas com vários modelos). A rede passa pelo mesmo ``PublicClient`` do Radar (proteção SSRF, sem cookies,
limite de bytes), respeitando robots.txt, intervalo entre requisições, timeout e novas tentativas limitadas.

Regras fixas: só páginas HTML públicas; nunca baixa imagens, PDFs, ZIPs, manuais ou catálogos; não acessa login,
formulários ou áreas restritas; não contorna CAPTCHA; não inventa código: o código do modelo é o texto exato publicado
pelo fabricante (zeros à esquerda preservados) e uma família só vira modelo quando o site identifica o modelo.
O resultado tem o mesmo formato de ``radar_extract.extract_product`` e é gravado pelo fluxo normal do Radar.
"""
from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from app.services.html_tree import parse, table_rows
from app.services.radar_extract import canonical_url, clean, clean_text

log = logging.getLogger("prm.radar.catalog")
FILE_EXTENSIONS = re.compile(r"\.(pdf|zip|rar|7z|gz|tar|jpe?g|png|gif|webp|bmp|svg|ico|mp4|avi|mov|wmv|webm|mp3|stp|step|"
                             r"igs|iges|dwg|dxf|exe|msi|dmg|apk|doc|docx|xls|xlsx|ppt|pptx|csv|txt|xml|json)$", re.I)
CODE_CHARS = re.compile(r"[A-Za-z]")
DIGITS = re.compile(r"\d")


def compact(value):
    return re.sub(r"[^a-z0-9]", "", clean(value).lower().replace("（", "(").replace("）", ")"))


DESCRIPTIVE_WORDS = frozenset("""cable cables meter meters weight including extension universal customized model name type
length power communication controller connector sensor series version kit left right with without and for the""".split())


def looks_like_code(value):
    """Código de modelo publicado (letras + dígitos, sem texto descritivo): 'SR5320', 'SCI00532', 'IXIO-DT3', 'Solis B0555'.

    '3-meter cable', 'Weight(including 2m cable)g' e 'Power cable' não são códigos."""
    value = clean(value, 120)
    if not value or not CODE_CHARS.search(value) or not DIGITS.search(value) or len(value.split()) > 3 or len(compact(value)) < 3:
        return False
    words = [w.lower() for w in re.findall(r"[A-Za-z]+", value)]
    if any(w in DESCRIPTIVE_WORDS for w in words):
        return False
    return any(CODE_CHARS.search(token) and DIGITS.search(token) for token in re.split(r"[\s/]+", value))


@dataclass
class CatalogRun:
    """Contadores e diagnóstico de UMA varredura (vão para as métricas da pesquisa e para o relatório)."""
    products: list = field(default_factory=list)
    pages: int = 0
    listing_pages: int = 0
    product_pages: int = 0
    found: int = 0
    duplicates: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    limitations: list = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    categories: Counter = field(default_factory=Counter)
    coverage: dict = field(default_factory=dict)

    def summary(self):
        kinds = Counter((p.get("catalog") or {}).get("record_type", "") for p in self.products)
        return {"paginas_processadas": self.pages, "paginas_de_listagem": self.listing_pages,
                "paginas_de_produto": self.product_pages, "produtos_encontrados": self.found,
                "produtos_unicos": len(self.products), "duplicidades_descartadas": len(self.duplicates),
                "erros": len(self.errors), "tipos_de_registro": dict(kinds), "ignorados": dict(self.skipped),
                "categorias": dict(self.categories.most_common()), "cobertura": self.coverage}


class Fetcher:
    """GET de página HTML do próprio site com robots.txt, intervalo, nova tentativa e registro de cada falha."""

    def __init__(self, client, *, host, robots=None, user_agent="", delay=0.0, retries=2, max_pages=2500, sleeper=time.sleep,
                 cancelled=lambda: False, run=None, max_bytes=None, deadline=None, clock=time.monotonic):
        self.client, self.host, self.robots, self.user_agent = client, host, robots, user_agent
        self.deadline, self.clock = deadline, clock   # orçamento total da pesquisa (relógio monotônico)
        self.delay, self.retries, self.max_pages, self.sleeper = delay, retries, max_pages, sleeper
        self.cancelled, self.run, self.max_bytes = cancelled, run or CatalogRun(), max_bytes
        self.requests = 0

    def allowed(self, url, sitemap=False):
        parts = urlsplit(url)
        if parts.hostname != self.host:
            self.run.skipped["outro_dominio"] += 1; return False
        if FILE_EXTENSIONS.search(parts.path) and not (sitemap and parts.path.lower().endswith(".xml")):
            self.run.skipped["arquivo_nao_baixado"] += 1; return False
        if self.robots and not self.robots.can_fetch(self.user_agent, url):
            self.run.skipped["bloqueado_robots"] += 1; return False
        return True

    def get(self, url, *, optional=False, sitemap=False):
        from app.services.radar_discovery import DiscoveryError, RateLimited
        from app.services.supplier_web import Blocked, site_host
        if self.cancelled():
            raise CatalogCancelled()
        if self.deadline is not None and self.clock() > self.deadline:
            raise CatalogTimeout()
        if self.run.pages >= self.max_pages:
            if "limite_paginas" not in self.run.skipped:
                self.run.limitations.append(f"Limite de {self.max_pages} páginas por varredura atingido; a cobertura é parcial.")
            self.run.skipped["limite_paginas"] += 1
            return None
        if not self.allowed(url, sitemap):
            return None
        for attempt in range(self.retries + 1):
            if self.requests and self.delay:
                self.sleeper(self.delay)
            self.requests += 1
            try:
                final, body, status = self.client.get(url, allow_missing=True, allowed_site=site_host(self.host),
                                                      max_bytes=self.max_bytes)
                self.run.pages += 1
                if status != 200 or not body:
                    if not optional:
                        self.run.errors.append({"url": url, "error": f"HTTP {status}"})
                    log.info("catálogo: %s HTTP %s", url, status)
                    return None
                if urlsplit(final).hostname != self.host:
                    self.run.skipped["redirecionado_para_fora"] += 1
                    return None
                return final, body
            except RateLimited:
                raise
            except Blocked as exc:
                self.run.errors.append({"url": url, "error": f"bloqueado: {str(exc)[:160]}"})
                return None
            except DiscoveryError as exc:
                transient = not str(exc).startswith("HTTP 4")
                if transient and attempt < self.retries:
                    log.warning("catálogo: falha temporária em %s (%s); nova tentativa %d", url, exc, attempt + 1)
                    self.sleeper(min(30, (self.delay or 1) * (2 ** attempt)))
                    continue
                self.run.pages += 1
                self.run.errors.append({"url": url, "error": str(exc)[:200], "tentativas": attempt + 1})
                log.warning("catálogo: erro em %s: %s", url, exc)
                return None
        return None


class CatalogCancelled(Exception):
    pass


class CatalogTimeout(CatalogCancelled):
    """Tempo máximo da pesquisa (radar_max_search_seconds) atingido durante a varredura."""


def _product(adapter, *, title, model="", part_number="", category="", subcategory="", family="", description="",
             specs=None, features=None, url, language="en", record_type="modelo", source_data=None, technologies=None,
             versions=None, shared_page=False):
    specs = dict(specs or {})
    path = " / ".join(x for x in (category, subcategory, family) if x)
    catalog = {"adapter": adapter.code, "record_type": record_type, "category": category, "subcategory": subcategory,
               "family": family, "features": list(features or [])[:40], "technologies": list(technologies or []),
               "versions": list(versions or [])[:60], "source_data": source_data or {}, "page_url": url}
    if subcategory: specs.setdefault("Subcategoria", subcategory)
    if family: specs.setdefault("Família/série", family)
    if technologies: specs.setdefault("Tecnologia", ", ".join(technologies))
    if features: specs.setdefault("Características", " | ".join(features)[:1500])
    if versions: specs.setdefault("Versões", " | ".join(v.get("title", "") for v in versions)[:1500])
    specs.setdefault("Tipo de registro", {"modelo": "Modelo", "versao": "Versão", "familia": "Família/produto",
                                          "acessorio": "Acessório", "variante": "Variante"}.get(record_type, record_type))
    return {"title": clean(title, 500), "brand": adapter.brand, "manufacturer": adapter.brand, "model": clean(model, 240),
            "part_number": clean(part_number, 240), "category": clean(path or category, 240),
            "description": clean_text(description, 50_000), "image_url": "", "source_company": adapter.name,
            "source_url": canonical_url(url), "price": None, "currency": "", "brand_source": "catalogo_fabricante",
            "language": language, "specifications": {clean(k, 120): clean(v, 500) for k, v in specs.items() if clean(k) and clean(v)},
            "catalog": catalog, "shared_page": shared_page}


def _identity(product):
    code = product.get("part_number") or product.get("model") or product.get("title")
    return compact(code) or product["source_url"]


def _meta(root, name):
    for node in root.find_all("meta"):
        if (node.attrs.get("name") or node.attrs.get("property") or "").lower() == name:
            return clean(node.attrs.get("content"), 2000)
    return ""


def _sitemap_locs(body):
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    return [clean(n.text, 2000) for n in root.iter() if n.tag.rsplit("}", 1)[-1] == "loc" and n.text]


class CatalogAdapter:
    code = name = brand = base_url = description = ""

    def __init__(self, fetcher, run):
        self.fetcher, self.run = fetcher, run
        self.seen_keys = {}

    def add(self, product):
        """Um produto por código/modelo dentro do fabricante; a mesma peça em outra URL conta como duplicidade."""
        self.run.found += 1
        key = _identity(product)
        kept = self.seen_keys.get(key)
        application = (product.get("specifications") or {}).get("Aplicação", "")
        if (kept is not None and not product["part_number"] and kept["source_url"] != product["source_url"] and application
                and application != (kept.get("specifications") or {}).get("Aplicação", "")):
            # Mesmo nome, páginas e descrições diferentes (ex.: "NS-J" com e sem logotipo): itens distintos, sem código.
            product["model"] = product["title"] = clean(f"{product['title']} {application}", 240)
            key = _identity(product)
            kept = self.seen_keys.get(key)
        if kept is not None:
            better = len(product["specifications"]) > len(kept["specifications"]) and not product.get("shared_page")
            self.run.duplicates.append({"chave": key, "descartado": (kept if better else product)["source_url"],
                                        "mantido": (product if better else kept)["source_url"]})
            if better:
                self.run.products[self.run.products.index(kept)] = product
                self.seen_keys[key] = product
            return
        self.seen_keys[key] = product
        self.run.products.append(product)
        self.run.categories[(product.get("catalog") or {}).get("category") or "(sem categoria)"] += 1


# --------------------------------------------------------------------------------------------------- SinceVision
class SinceVisionCatalog(CatalogAdapter):
    code, name, brand = "sincevision", "SinceVision", "SinceVision"
    base_url = "https://www.sincevision.com/"
    description = "Sensores industriais (perfiladores 3D, deslocamento a laser, confocal, borda, espectro) e câmeras científicas"
    ROOTS = ("/industrial-sensors", "/industrial-sensor/", "/scientific-imaging")
    ACCESSORY = re.compile(r"^/[a-z0-9]+/\d+/?$")
    EXCLUDED_SEGMENTS = {"news", "support", "downloads", "download", "user", "about", "industry-applications", "contact",
                         "careers", "search", "thank-you", "case", "cases", "solution", "solutions"}

    def in_scope(self, url, from_product_section=False):
        parts = urlsplit(url)
        if parts.hostname != urlsplit(self.base_url).hostname or parts.query:
            return False
        path = parts.path.rstrip("/") or "/"
        if path.startswith(self.ROOTS):
            return True
        first = path.strip("/").split("/")[0]
        return bool(from_product_section and self.ACCESSORY.match(path) and first not in self.EXCLUDED_SEGMENTS)

    def run_crawl(self, limit):
        base = self.base_url
        queue, queued = [], set()

        def push(url, from_product=False):
            url = canonical_url(url, base)
            if url and url not in queued and self.in_scope(url, from_product):
                queued.add(url); queue.append(url)

        home = self.fetcher.get(base)
        if home:
            root = parse(home[1])
            for link in root.links():
                push(link)
        sitemap = self.fetcher.get(urljoin(base, "/sitemap.xml"), optional=True, sitemap=True)
        sitemap_urls = set()
        if sitemap:
            for loc in _sitemap_locs(sitemap[1]):
                url = canonical_url(loc, base)
                if url and self.in_scope(url):
                    sitemap_urls.add(url); push(url)
        tables = {}
        visited = set()
        while queue and len(self.run.products) < limit:
            url = queue.pop(0)
            if url in visited: continue
            visited.add(url)
            fetched = self.fetcher.get(url)
            if not fetched: continue
            final, body = fetched
            root = parse(body)
            info = root.find(cls="c-product-info1")
            heading = info.find("h1") if info else None
            if heading and heading.text():
                self.run.product_pages += 1
                for product in self.model_products(root, final, info, heading.text()):
                    self.add(product)
            else:
                self.run.listing_pages += 1
            for model, row in self.comparison_rows(root, final):
                tables.setdefault(compact(model), row)
            main = root.find("main") or root
            for section in main.find_all("section"):
                product_section = any(c.startswith("c-product") for c in section.classes())
                for link in section.links():
                    push(link, product_section)
            for link in (main.find(cls="public-menu2") or main).links():
                push(link)
        missing_from_pages = 0
        for key, row in tables.items():
            if key in self.seen_keys or len(self.run.products) >= limit:
                continue
            missing_from_pages += 1
            self.add(row)                  # modelo listado só na tabela comparativa da série
        self.run.coverage = {"urls_sitemap_no_escopo": len(sitemap_urls),
                             "urls_sitemap_visitadas": len(sitemap_urls & visited),
                             "urls_descobertas_na_navegacao": len(visited - sitemap_urls),
                             "modelos_em_tabelas_comparativas": len(tables),
                             "modelos_somente_em_tabela": missing_from_pages,
                             "fila_restante": len(queue)}
        if queue:
            self.run.limitations.append(f"{len(queue)} páginas do catálogo não foram visitadas (limite de produtos/páginas).")

    def breadcrumb(self, root):
        box = root.find(cls="public-breadcrumb")
        left = box.find(cls="c-left") if box else None
        names = [a.text() for a in (left.find_all("a") if left else [])]
        return [n for n in names if n and n.lower() not in {"front page", "home", "首页"}]

    def model_products(self, root, url, info, heading):
        trail = self.breadcrumb(root)
        if trail and compact(trail[-1]) == compact(heading):
            trail = trail[:-1]
        accessory = bool(trail) and "accessor" in trail[0].lower()
        category = trail[0] if trail else ""
        subcategory = trail[1] if len(trail) > 1 else ""
        family = " / ".join(trail[2:]) if len(trail) > 2 else ""
        text = info.text("\n").split("\n")
        features = []
        for line in text[1:]:
            if line.lower().startswith(("request a trial", "compare products", "favorites", "saved to favorites")): break
            if line != heading: features.append(line)
        specs_section = root.find(cls="c-product-info2")
        rows = []
        for table in (specs_section or root).find_all("table"):
            rows.extend(table_rows(table))
        accessories = []
        acc = root.find(cls="c-product-info3")
        if acc:
            accessories = [line for line in acc.text("\n").split("\n")[1:] if line and len(line) < 80]
        description = _meta(root, "description") or _meta(root, "og:description")
        source = {"breadcrumb": trail, "titulo_pagina": heading, "linhas_tabela": rows[:80],
                  "acessorios_compativeis": accessories[:40]}
        record = "acessorio" if accessory else "modelo"
        if rows and rows[0] and rows[0][0].strip().lower() in {"model", "model no.", "model number", "型号"} and len(rows[0]) > 2:
            models = [m for m in rows[0][1:] if m]
            if len(set(compact(m) for m in models)) > 1:            # tabela com vários modelos: um produto por coluna
                for index, model in enumerate(rows[0][1:], 1):
                    if not model: continue
                    specs = {r[0]: r[index] for r in rows[1:] if len(r) > index and r[0] and r[index] not in ("", "/")}
                    yield _product(self, title=model, model=model, part_number=model, category=category, subcategory=subcategory,
                                   family=family or heading, description=description, specs=specs, features=features, url=url,
                                   record_type=record, source_data={**source, "coluna": index}, shared_page=True)
                return
        specs, variants, named = {}, [], []
        model_code = heading
        for row in rows:
            if len(row) < 2 or not row[0]: continue
            label, value = row[0], " ".join(v for v in row[1:] if v and v != row[0]) or row[1]
            if label.strip().lower() in {"model", "model no.", "model number", "型号"}:
                model_code = value or heading
                continue
            if value in ("", "/"): continue
            specs.setdefault(label, value)
            if looks_like_code(value) and compact(value).startswith(compact(heading)) and compact(value) != compact(heading):
                variants.append((label, value))
            if label.strip().lower() in {"name", "part number", "名称"}:
                named = [code.strip() for code in re.split(r"\s*/\s*", value) if looks_like_code(code.strip())]
        if accessories: specs.setdefault("Acessórios compatíveis", " | ".join(accessories)[:500])
        if not looks_like_code(model_code) and named:
            # Página de família de cabos: o código de cada item está na linha "Name" ("SCB-EF-HA3-5m/SCB-EF-HA3-10m").
            for code in named:
                yield _product(self, title=f"{heading} {code}", model=code, part_number=code, category=category,
                               subcategory=subcategory, family=family or heading, description=description,
                               specs={**specs, "Família": heading}, features=features, url=url,
                               record_type=record if len(named) == 1 else "variante", source_data={**source, "codigo_da_linha_name": code},
                               shared_page=len(named) > 1)
            return
        yield _product(self, title=heading, model=model_code, part_number=model_code if looks_like_code(model_code) else "",
                       category=category, subcategory=subcategory, family=family, description=description, specs=specs,
                       features=features, url=url, record_type=record, source_data=source)
        for label, value in variants:          # ex.: cabo SCB-HCAM-HR2 -> "3-meter cable: SCB-HCAM-HR2-3m"
            yield _product(self, title=value, model=value, part_number=value, category=category, subcategory=subcategory,
                           family=family or heading, description=description, specs={**specs, "Variante de": heading, "Opção": label},
                           url=url, record_type="variante", source_data={**source, "variante": label}, shared_page=True)

    def comparison_rows(self, root, url):
        """Tabelas comparativas das séries: uma linha por modelo (só usadas se o modelo não tiver página própria)."""
        for table in root.find_all("table"):
            rows = table_rows(table)
            if len(rows) < 2 or not rows[0] or rows[0][0].strip().lower() != "model": continue
            header = rows[0]
            # Comparativa = modelos nas LINHAS e atributos no cabeçalho; ficha técnica (2 colunas) ou tabela com modelos
            # nas colunas não entra aqui.
            if len(header) < 3 or sum(looks_like_code(h) for h in header[1:]) * 2 >= len(header) - 1: continue
            links = {}
            for tr in table.find_all("tr"):
                for a in tr.find_all("a"):
                    href = canonical_url(a.attrs.get("href", ""), url)
                    if href and self.in_scope(href): links[compact(a.text())] = href
            trail = self.breadcrumb(root)
            for row in rows[1:]:
                if not row or not looks_like_code(row[0]): continue
                specs = {header[i]: row[i] for i in range(1, min(len(header), len(row)))
                         if header[i] and row[i] and header[i].lower() not in {"compare", "favorites"}}
                yield row[0], _product(self, title=row[0], model=row[0], part_number=row[0],
                                       category=trail[0] if trail else "", subcategory=trail[1] if len(trail) > 1 else "",
                                       family=" / ".join(trail[2:]) if len(trail) > 2 else "", specs=specs, url=url,
                                       source_data={"tabela_comparativa": url, "linha": row, "pagina_do_modelo": links.get(compact(row[0]), "")},
                                       shared_page=True)


# ------------------------------------------------------------------------------------------------------ BEA Asia
class BeaSensorsAsiaCatalog(CatalogAdapter):
    code, name, brand = "beasensors-asia", "BEA Sensors Asia", "BEA"
    base_url = "https://asia.beasensors.com/"
    description = "Sensores para portas automáticas, portões, AGV/AMR, transporte e proteção de ativos (catálogo Ásia)"
    LANGS = ("en", "zh", "ja")
    PRODUCT_PATH = re.compile(r"^/(en|zh|ja)/(product|accessory|fujian)/[^/]+/?$")
    LANG_SUFFIX = re.compile(r"\s*[-–]\s*(EN|CN|JA|JP|ZH)\s*$")

    def run_crawl(self, limit):
        base = self.base_url
        listed, order = {}, []
        for start in ("/en/products/", "/en/products/?accessories=yes"):
            url, pages = urljoin(base, start), 0
            while url and pages < 60:
                fetched = self.fetcher.get(url)
                if not fetched: break
                pages += 1
                self.run.listing_pages += 1
                root = parse(fetched[1])
                new = 0
                for card in root.find_all(cls="cta-product"):
                    link = next((a.attrs.get("href") for a in card.find_all("a") if a.attrs.get("href")), "")
                    href = canonical_url(link, url)
                    if not href or not self.PRODUCT_PATH.match(urlsplit(href).path): continue
                    if href not in listed:
                        new += 1; order.append(href)
                        heading = card.find(cls="h4")
                        listed[href] = {"nome": heading.text() if heading else "",
                                        "subtitulo": (card.find(cls="cta-product__subtitle") or card).text() if card.find(cls="cta-product__subtitle") else "",
                                        "tags": [t.text() for t in card.find_all(cls="cta-product__tag")], "listagem": url}
                more = next((a.attrs.get("href") for a in root.find_all("a") if "load-more" in a.attrs.get("class", "")
                             or "cta--highlighted--load-more" in a.attrs.get("class", "")), "")
                nxt = canonical_url(more.strip(), url) if more else ""
                url = nxt if nxt and new else ""          # sem itens novos: fim da paginação
        sitemap_urls = {lang: set() for lang in self.LANGS}
        for name in ("product-sitemap.xml", "accessory-sitemap.xml"):
            fetched = self.fetcher.get(urljoin(base, name), optional=True, sitemap=True)
            for loc in _sitemap_locs(fetched[1]) if fetched else []:
                href = canonical_url(loc, base)
                match = self.PRODUCT_PATH.match(urlsplit(href).path) if href else None
                if match: sitemap_urls[match.group(1)].add(href)
        english = list(order) + sorted(sitemap_urls["en"] - set(order))
        alternates, visited = set(), set()
        for url in english:
            if len(self.run.products) >= limit: break
            visited.add(url)
            for product in self.product_records(url, listed.get(url), alternates):
                self.add(product)
        # Produtos publicados só em chinês/japonês (sem página equivalente em inglês ligada por hreflang)
        only_local = sorted((sitemap_urls["zh"] | sitemap_urls["ja"]) - alternates)
        groups = set()
        for url in only_local:
            if len(self.run.products) >= limit: break
            if url in alternates: continue                 # já coberto por outra página no idioma local
            visited.add(url)
            for product in self.product_records(url, None, alternates, language=urlsplit(url).path.split("/")[1]):
                groups.add(url)
                self.add(product)
        self.run.coverage = {"itens_na_listagem": len(order), "urls_sitemap_en": len(sitemap_urls["en"]),
                             "urls_sitemap_en_fora_da_listagem": len(sitemap_urls["en"] - set(order)),
                             "urls_sitemap_zh_ja": len(sitemap_urls["zh"] | sitemap_urls["ja"]),
                             "zh_ja_cobertas_por_hreflang": len((sitemap_urls["zh"] | sitemap_urls["ja"]) & alternates),
                             "zh_ja_somente_idioma_local": len(groups), "paginas_de_produto_visitadas": len(visited)}
        if only_local:
            self.run.limitations.append(f"{len(groups)} página(s) existem só em chinês/japonês; foram coletadas no idioma original.")

    def _title(self, root):
        """Só a ficha de produto/acessório tem este título; listagens ("退市产品", obsoletos) não viram produto."""
        node = root.find(cls="header-products__display__name__title")
        return node.text() if node else ""

    def product_records(self, url, card, alternates, language="en"):
        fetched = self.fetcher.get(url)
        if not fetched: return
        final, body = fetched
        self.run.product_pages += 1
        root = parse(body)
        for link in root.find_all("link", attr={"rel": "alternate"}):
            href = canonical_url(link.attrs.get("href", ""), final)
            if href: alternates.add(href)
        raw_title = self._title(root)
        if not raw_title:
            self.run.skipped["pagina_nao_e_ficha_de_produto"] += 1
            log.info("catálogo: %s não é ficha de produto", final); return
        title = self.LANG_SUFFIX.sub("", raw_title).strip() or raw_title
        accessory = "/accessory/" in final or "/fujian/" in final
        subtitle_node = root.find(cls="header-products__display__name__subtitle")
        subtitle = subtitle_node.text() if subtitle_node else (card or {}).get("subtitulo", "")
        tech_node = root.find(cls="header-products__display__name__extras-infos")
        technologies = []
        if tech_node:
            label = tech_node.find(cls="header-products__display__name__extras-infos__label")
            value = tech_node.text().replace(label.text() if label else "", "", 1).strip(" :")
            technologies = [t.strip() for t in re.split(r"\s*[,/]\s*(?![^()]*\))", value) if t.strip()] if value else []
        technologies = technologies or [t for t in (card or {}).get("tags", []) if not re.search(r"\bEN\s?\d|DIN|UL\b|CE\b", t)]
        norms = [t for t in (card or {}).get("tags", []) if re.search(r"\bEN\s?\d|DIN|UL\b|CE\b", t)]
        description = ""
        desc = root.find(cls="product-description__content__text") or root.find(cls="product-title__description")
        if desc: description = desc.text()
        description = description or _meta(root, "description")
        features = []
        for item in root.find_all(cls="product-features__item"):
            head = item.find(["h3", "h4", "strong", "h5"])
            text = item.text()
            features.append(f"{head.text()}: {text[len(head.text()):].strip()}" if head and text.startswith(head.text()) else text)
        segments = []
        for card_app in root.find_all(cls="related-applications__list"):
            for entry in card_app.children:
                if hasattr(entry, "tag"):
                    words = [re.sub(r"\s*(learn more|了解更多|詳細はこちら)$", "", line, flags=re.I).strip()
                             for line in entry.text("\n").split("\n")]
                    words = [w for w in words if w]
                    if words: segments.append(words)
        category = segments[0][0] if segments else ("Accessories" if accessory else "")
        subcategory = " | ".join(dict.fromkeys(" / ".join(s[1:]) for s in segments if len(s) > 1))
        compatibility = []
        for item in root.find_all(cls="product-accessories__item"):
            lines = [line for line in item.text("\n").split("\n") if line and "see the" not in line.lower()]
            if lines: compatibility.append(" - ".join(lines[:2]))
        specs, versions, accessories = {}, [], []
        tables = root.find_all("table")
        if not accessory:
            spec_page = self.fetcher.get(final.rstrip("/") + "/specs/", optional=True)
            if spec_page:
                tables = parse(spec_page[1]).find_all("table") or tables
            versions_page = self.fetcher.get(final.rstrip("/") + "/versions-accessories/", optional=True)
            if versions_page:
                vroot = parse(versions_page[1])
                for item in vroot.find_all(cls="product-versions__item"):
                    get = lambda c: (item.find(cls="product-versions__item__" + c) or item).text() if item.find(cls="product-versions__item__" + c) else ""
                    version = {"title": get("title"), "description": get("description"), "code": get("version")}
                    if version["title"]: versions.append(version)
                accessories = [a.text("\n").split("\n")[0] for a in vroot.find_all("a") if "/accessory/" in a.attrs.get("href", "")
                               or "/fujian/" in a.attrs.get("href", "")]
        for table in tables:
            for row in table_rows(table):
                if len(row) >= 2 and row[0] and row[1]:
                    specs.setdefault(row[0], " ".join(dict.fromkeys(v for v in row[1:] if v)))
        if norms: specs.setdefault("Normas", ", ".join(norms))
        if compatibility: specs.setdefault("Compatível com", " | ".join(compatibility)[:500])
        if accessories: specs.setdefault("Acessórios", " | ".join(dict.fromkeys(accessories))[:500])
        if subtitle: specs.setdefault("Aplicação", subtitle)
        distinct_versions = [v for v in versions if compact(v["title"]) and compact(v["title"]) != compact(title)]
        source = {"titulo_original": raw_title, "listagem": card or {}, "segmentos": segments, "versoes": versions,
                  "compatibilidade": compatibility, "idioma": language}
        record = "acessorio" if accessory else ("familia" if distinct_versions else "modelo")
        # Sem versões publicadas, o nome com letras+dígitos é o próprio modelo ("LZR®-P220"); com versões é família.
        # "LZR®-I100 /-I110" nomeia dois modelos: sem versões que os separem, fica como família, sem código.
        part = title if (not distinct_versions and "/" not in title and looks_like_code(title)) else ""
        if not part and not distinct_versions and "/" in title and record == "modelo":
            record = "familia"
        yield _product(self, title=title, model=title, part_number=part, category=category, subcategory=subcategory,
                       description=description, specs=specs, features=features, url=final, language=language,
                       record_type=record, source_data=source, technologies=technologies, versions=versions)
        for version in distinct_versions:
            code = version["code"] or (version["title"] if looks_like_code(version["title"]) else "")
            yield _product(self, title=version["title"], model=version["title"], part_number=code, category=category,
                           subcategory=subcategory, family=title, description=version["description"] or description,
                           specs={**specs, "Versão de": title}, url=final, language=language, record_type="versao",
                           source_data={**source, "versao": version}, technologies=technologies, shared_page=True)


ADAPTERS = {cls.code: cls for cls in (SinceVisionCatalog, BeaSensorsAsiaCatalog)}


def adapter_info():
    return [{"code": cls.code, "name": cls.name, "brand": cls.brand, "base_url": cls.base_url, "description": cls.description}
            for cls in ADAPTERS.values()]


def crawl_catalog(code, client, *, host, robots, user_agent, delay, limit, max_pages, retries=2, sleeper=time.sleep,
                  cancelled=lambda: False, max_bytes=None, deadline=None, clock=time.monotonic):
    """Executa a varredura de um fabricante e devolve ``CatalogRun`` (produtos + contadores).
    ``deadline`` (relógio monotônico) encerra a varredura com resultado parcial ao fim do tempo da pesquisa."""
    run = CatalogRun()
    fetcher = Fetcher(client, host=host, robots=robots, user_agent=user_agent, delay=delay, retries=retries,
                      max_pages=max_pages, sleeper=sleeper, cancelled=cancelled, run=run, max_bytes=max_bytes,
                      deadline=deadline, clock=clock)
    adapter = ADAPTERS[code](fetcher, run)
    started = time.monotonic()
    try:
        adapter.run_crawl(limit)
    except CatalogTimeout:
        run.limitations.append("Tempo máximo da pesquisa atingido durante a varredura; resultado parcial.")
    except CatalogCancelled:
        run.limitations.append("Varredura cancelada pelo usuário; resultado parcial.")
    if len(run.products) >= limit:
        run.limitations.append(f"Limite de {limit} produtos atingido; pode haver mais produtos no catálogo.")
    run.coverage["duracao_segundos"] = round(time.monotonic() - started, 1)
    run.coverage["requisicoes"] = fetcher.requests
    log.info("catálogo %s: %s", code, run.summary())
    return run
