"""Produtos lidos por APIs PÚBLICAS do próprio site, antes do rastreamento de HTML.

Muitos sites não colocam os produtos no HTML: a página é montada no navegador a partir de uma API (Nuxt, Next, Vue,
React) ou a loja expõe uma API pública de catálogo. A coleta procura, nesta ordem:

1. **WooCommerce Store API** (``/wp-json/wc/store/v1/products``) e **Shopify** (``/products.json``): APIs públicas de
   vitrine, sem login, com nome, SKU, categorias, atributos e o link da página do produto.
2. **API do próprio site (SPA)**: lê os scripts do site (mesmo domínio), acha o endereço da API (``apiBase``,
   ``baseURL``...) e os caminhos de LEITURA de produtos (``/product/getProduct``, ``/api/products``...) e pagina a lista.

Segurança e respeito ao site:
- Só o mesmo domínio registrável (``en.trelin.cn`` -> ``api.trelin.cn``), pelo mesmo cliente com proteção contra SSRF.
- Só caminhos de leitura: nomes com get/list/search/query/find/page/all ou o próprio recurso; nunca submit, save, add,
  create, update, delete, order, cart, login, contact, sample... POST só com corpo de paginação (como o site faz).
- robots.txt do host da API, intervalo entre requisições, limite de páginas, de bytes e de produtos.
"""
import json
import re
from urllib.parse import urljoin, urlsplit

from app.services.radar_extract import canonical_url, clean, clean_text, plain

WRITE_WORDS = re.compile(r"(submit|save|add|create|insert|update|edit|delete|remove|del\b|upload|login|logout|register|"
                         r"signup|order|cart|checkout|pay|sample|contact|message|feedback|apply|subscribe|send|post|"
                         r"comment|vote|like|collect|favorite|download|captcha|sms|email|verify|token|auth|user)", re.I)
READ_VERB = re.compile(r"(^|/)(get|list|search|query|find|page|all|fetch|load)[A-Za-z]*$|/(products?|goods|items?|models?|"
                       r"skus?|catalog)/?$", re.I)
PRODUCT_WORD = re.compile(r"product|goods|model|sku|item|catalog|produto|series", re.I)
CODE_KEYS = ("code", "sku", "model", "model_no", "modelno", "model_code", "part_number", "partnumber", "part_no",
             "product_code", "productcode", "item_code", "itemcode", "mpn", "ref", "reference")
NAME_KEYS = ("name", "title", "product_name", "productname", "goods_name", "label")
BRAND_KEYS = ("brand", "brand_name", "vendor", "manufacturer")
DESC_KEYS = ("description", "desc", "series_desc", "summary", "short_description", "intro", "content", "body_html")
CATEGORY_KEYS = ("category", "category_name", "categoryname", "category_one", "category_two", "category_three",
                 "type_name", "product_type", "series", "family")
SKIP_KEYS = re.compile(r"(^|_)(id|ids|uuid|img|image|images|pic|photo|thumb|icon|logo|url|link|href|path|file|files|"
                       r"video|sort|order|status|is_hot|hot|create|created|update|updated|delete|deleted|time|date|"
                       r"version|tag_ids|lang|seo|meta|bg|token)(_|$)|_time$|_at$|^is_", re.I)
PAGING = {"page": 1, "pageNum": 1, "pageNo": 1, "current": 1, "pageSize": 100, "page_size": 100, "limit": 100,
          "size": 100, "per_page": 100}
MAX_SCRIPTS = 60
MAX_ENDPOINTS = 8
MAX_API_PAGES = 400
TWO_LEVEL_SUFFIXES = {"com.br", "net.br", "org.br", "ind.br", "eng.br", "com.cn", "net.cn", "org.cn", "co.uk", "com.au",
                      "co.jp", "co.kr", "com.tw", "com.hk", "com.mx", "com.ar", "co.in", "com.sg", "co.za"}


# Domínios onde cada cliente tem o próprio subdomínio: o escopo nunca se alarga para o domínio pai.
SHARED_HOSTING = ("github.io", "herokuapp.com", "vercel.app", "netlify.app", "pages.dev", "blogspot.com", "wordpress.com",
                  "myshopify.com", "web.app", "firebaseapp.com", "azurewebsites.net", "cloudfront.net", "amazonaws.com",
                  "wixsite.com", "squarespace.com", "webflow.io", "onrender.com", "fly.dev", "appspot.com")


def registrable(host):
    """Domínio que o site controla (en.trelin.cn -> trelin.cn). Conservador: IP, hospedagem compartilhada ou sufixo
    público de dois níveis desconhecido ("algo.co.xx") ficam no host exato."""
    host = (host or "").lower().rstrip(".").removeprefix("www.")
    if not host or re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", host):
        return host
    if any(host == s or host.endswith("." + s) for s in SHARED_HOSTING):
        return host
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_LEVEL_SUFFIXES:
        return ".".join(parts[-3:])
    if len(parts) >= 3 and len(parts[-2]) <= 3 and len(parts[-1]) == 2:
        return host                      # possível sufixo público de dois níveis fora da lista: não alarga
    return ".".join(parts[-2:])


def same_domain(url, base_url):
    host = (urlsplit(url).hostname or "").lower()
    domain = registrable(urlsplit(base_url).hostname)
    return bool(domain) and (host == domain or host.endswith("." + domain))


def _label(key):
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(key)).replace("_", " ").replace("-", " ").strip()
    return clean(text[:1].upper() + text[1:], 80)


def _scalar(value):
    if isinstance(value, bool) or value is None: return ""
    if isinstance(value, (int, float)): return str(value)
    if isinstance(value, str): return clean_text(value, 500)
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return clean(", ".join(str(v) for v in value if str(v).strip()), 500)
    return ""


def _first(record, keys):
    lowered = {str(k).lower(): v for k, v in record.items()}
    for key in keys:
        value = _scalar(lowered.get(key))
        if value and value != "0": return value
    return ""


def records_in(payload, depth=0):
    """A maior lista de objetos com cara de produto dentro da resposta JSON (até 4 níveis)."""
    best = []
    if depth > 4: return best
    if isinstance(payload, list):
        dicts = [x for x in payload if isinstance(x, dict)]
        if dicts and len(dicts) >= len(payload) * 0.8:
            keys = {str(k).lower() for d in dicts[:20] for k in d}
            if keys & set(CODE_KEYS + NAME_KEYS):
                best = dicts
        for item in payload[:50]:
            found = records_in(item, depth + 1)
            if len(found) > len(best): best = found
    elif isinstance(payload, dict):
        for value in payload.values():
            found = records_in(value, depth + 1)
            if len(found) > len(best): best = found
    return best


def record_product(record, *, page_url, source_company, site_brand=""):
    code = _first(record, CODE_KEYS)
    name = _first(record, NAME_KEYS)
    if not (code or name): return None
    title = name if not code or plain(code) in plain(name) else f"{name} {code}".strip()
    categories = [v for v in (_first({k: record.get(k)}, (k.lower(),)) for k in record
                              if str(k).lower() in CATEGORY_KEYS) if v]
    used = {k.lower() for k in record if str(k).lower() in set(CODE_KEYS + NAME_KEYS + BRAND_KEYS + DESC_KEYS + CATEGORY_KEYS)}
    specs = {}
    for key, value in record.items():
        if str(key).lower() in used or SKIP_KEYS.search(str(key)): continue
        text = _scalar(value)
        if text and text not in {"0", "-"} and len(specs) < 150:
            specs[_label(key)] = text
    brand = _first(record, BRAND_KEYS) or site_brand
    return {"title": clean(title, 500), "brand": clean(brand, 120), "manufacturer": "", "model": clean(code, 240),
            "part_number": clean(code, 240), "category": clean(" > ".join(dict.fromkeys(categories)), 240),
            "description": clean_text(_first(record, DESC_KEYS), 50_000), "image_url": "",
            "source_company": clean(source_company, 240), "source_url": canonical_url(page_url), "price": None,
            "currency": "", "brand_source": "api" if _first(record, BRAND_KEYS) else ("site" if site_brand else ""),
            "language": "", "specifications": specs, "shared_page": True, "api": True}


def _own_url(url, base_url):
    """Link do produto informado pela API só quando é do próprio site; senão, a página inicial."""
    value = canonical_url(url or "", base_url)
    return value if value and same_domain(value, base_url) else canonical_url(base_url)


# ----------------------------------------------------------------------------------------------- plataformas conhecidas
def woocommerce_products(fetch, base_url, source_company, limit, cancelled, notes):
    prefix = urlsplit(base_url).path.rstrip("/")
    root = urljoin(base_url, prefix + "/wp-json/wc/store/v1/products")
    products = []
    for page in range(1, MAX_API_PAGES + 1):
        if cancelled() or len(products) >= limit: break
        data = fetch("GET", root, params={"per_page": 100, "page": page})
        if not isinstance(data, list) or not data: break
        for item in data:
            if not isinstance(item, dict): continue
            specs = {clean(a.get("name"), 80): clean(", ".join(t.get("name", "") for t in a.get("terms", []) if isinstance(t, dict)), 500)
                     for a in item.get("attributes", []) if isinstance(a, dict)}
            categories = [clean(c.get("name"), 120) for c in item.get("categories", []) if isinstance(c, dict)]
            prices = item.get("prices") or {}
            price = None
            try:
                if prices.get("price"): price = int(prices["price"]) / 10 ** int(prices.get("currency_minor_unit", 2))
            except (TypeError, ValueError):
                price = None
            brands = [clean(b.get("name"), 120) for b in item.get("brands", []) if isinstance(b, dict)]
            products.append({"title": clean(item.get("name"), 500), "brand": brands[0] if brands else "", "manufacturer": "",
                             "model": "", "part_number": clean(item.get("sku"), 240), "category": " > ".join(categories)[:240],
                             "description": clean_text(item.get("description") or item.get("short_description"), 50_000),
                             "image_url": "", "source_company": clean(source_company, 240),
                             "source_url": _own_url(item.get("permalink"), base_url), "price": price,
                             "currency": clean(prices.get("currency_code"), 8), "brand_source": "api" if brands else "",
                             "language": "", "specifications": {k: v for k, v in specs.items() if k and v}, "api": True})
        if len(data) < 100: break
    if products: notes.append(f"WooCommerce Store API pública: {len(products)} produto(s) lido(s).")
    return products[:limit]


def shopify_products(fetch, base_url, source_company, limit, cancelled, notes):
    root = urljoin(base_url, "/products.json")
    products = []
    for page in range(1, MAX_API_PAGES + 1):
        if cancelled() or len(products) >= limit: break
        data = fetch("GET", root, params={"limit": 250, "page": page})
        items = data.get("products") if isinstance(data, dict) else None
        if not items: break
        for item in items:
            if not isinstance(item, dict): continue
            variants = [v for v in item.get("variants", []) if isinstance(v, dict)]
            sku = next((clean(v.get("sku"), 240) for v in variants if v.get("sku")), "")
            specs = {clean(o.get("name"), 80): clean(", ".join(map(str, o.get("values", []))), 500)
                     for o in item.get("options", []) if isinstance(o, dict) and o.get("name") != "Title"}
            if len(variants) > 1:
                specs["Variantes (SKU)"] = clean(", ".join(v.get("sku") or v.get("title", "") for v in variants), 500)
            if item.get("tags"): specs["Tags"] = _scalar(item["tags"])
            price = None
            try: price = float(variants[0].get("price")) if variants and variants[0].get("price") else None
            except (TypeError, ValueError): price = None
            products.append({"title": clean(item.get("title"), 500), "brand": clean(item.get("vendor"), 120),
                             "manufacturer": "", "model": "", "part_number": sku,
                             "category": clean(item.get("product_type"), 240),
                             "description": clean_text(item.get("body_html"), 50_000), "image_url": "",
                             "source_company": clean(source_company, 240),
                             "source_url": _own_url(urljoin(base_url, "/products/" + str(item.get("handle", ""))), base_url),
                             "price": price, "currency": "", "brand_source": "api" if item.get("vendor") else "",
                             "language": "", "specifications": {k: v for k, v in specs.items() if k and v}, "api": True})
        if len(items) < 250: break
    if products: notes.append(f"API pública da loja Shopify: {len(products)} produto(s) lido(s).")
    return products[:limit]


# ------------------------------------------------------------------------------------------------ API do próprio site
API_BASE = re.compile(r"(?:apiBase|apiUrl|apiURL|API_URL|API_BASE|BASE_API|baseApi|baseURL|baseUrl|VITE_API_[A-Z_]*|"
                      r"NEXT_PUBLIC_API[A-Z_]*|NUXT_PUBLIC_API[A-Z_]*)\s*(?:[:=]|\|\|)\s*[\"'`](https?://[^\"'`\s]{4,120}|/[^\"'`\s]{0,60})[\"'`]")
ENDPOINT = re.compile(r"[\"'`](/[A-Za-z][A-Za-z0-9_/-]{2,80})[\"'`]")
# <script src> e também os pedaços pré-carregados (<link rel="modulepreload|preload" href="...js">) das SPAs.
CHUNK_REF = re.compile(r"[\"'`](\.{1,2}/[A-Za-z0-9_./-]+\.m?js|/_nuxt/[A-Za-z0-9_./-]+\.m?js|/_next/static/[A-Za-z0-9_./-]+\.js)[\"'`]")
SCRIPT_SRC = re.compile(r"<(?:script[^>]+src|link[^>]+href)=[\"']([^\"']+\.m?js(?:\?[^\"']*)?)[\"']", re.I)


def api_candidates(scripts_text, page_html, base_url):
    """(bases de API do mesmo domínio, caminhos de leitura de produto), na ordem em que aparecem."""
    bases = []
    for text in [page_html] + scripts_text:
        for raw in API_BASE.findall(text):
            url = urljoin(base_url, raw)
            if url.startswith("http") and same_domain(url, base_url) and url not in bases:
                bases.append(url.rstrip("/"))
    paths = []
    for text in scripts_text:
        for path in ENDPOINT.findall(text):
            name = path.rsplit("/", 1)[-1]
            if (PRODUCT_WORD.search(path) and READ_VERB.search(path) and not WRITE_WORDS.search(path)
                    and not re.search(r"\.(js|css|png|jpe?g|svg|html?)$", path) and name not in {"list", "item"}
                    and path not in paths):
                paths.append(path)
    # Listas de produto antes de categorias/séries/arquivos (a lista completa traz os modelos).
    paths.sort(key=lambda p: (not re.search(r"(getProduct|products?$|goods|getModel|models?$|getList|list)", p, re.I),
                              bool(re.search(r"categor|area|file|series|option|dict", p, re.I)), len(p)))
    return bases, paths


def spa_products(fetch, get_text, base_url, home_html, source_company, limit, cancelled, notes, site_brand=""):
    scripts, queue, seen_js = [], [urljoin(base_url, src) for src in SCRIPT_SRC.findall(home_html)], set()
    while queue and len(seen_js) < MAX_SCRIPTS:
        url = queue.pop(0)
        if url in seen_js or not same_domain(url, base_url): continue
        seen_js.add(url)
        text = get_text(url)
        if not text: continue
        scripts.append(text)
        # Pedaços carregados sob demanda (import("./DBVnmyta.js")): é neles que ficam as chamadas de API das telas.
        for ref in CHUNK_REF.findall(text):
            target = urljoin(url, ref)
            if target not in seen_js and target not in queue: queue.append(target)
    bases, paths = api_candidates(scripts, home_html, base_url)
    if not bases or not paths:
        return []
    page_url = base_url
    for base in bases[:2]:
        for path in paths[:MAX_ENDPOINTS]:
            if cancelled(): return []
            endpoint = base + path
            products, seen, method = [], set(), None
            for page in range(1, MAX_API_PAGES + 1):
                paging = {k: (page if v == 1 else v) for k, v in PAGING.items()}
                data, records = None, []
                for verb in ([method] if method else ["GET", "POST"]):
                    if verb == "POST" and not re.search(r"(^|/)(get|list|search|query|find|page|load)", path, re.I):
                        continue
                    data = fetch(verb, endpoint, params=paging if verb == "GET" else None,
                                 body=paging if verb == "POST" else None)
                    records = records_in(data) if data is not None else []
                    if records: method = verb; break
                if not records: break
                fresh = 0
                for record in records:
                    product = record_product(record, page_url=page_url, source_company=source_company, site_brand=site_brand)
                    if not product: continue
                    key = plain(product["part_number"] or product["title"])
                    if key in seen: continue
                    seen.add(key); fresh += 1; products.append(product)
                if not fresh or len(products) >= limit or len(records) < 10: break
            if len(products) >= 3 and any(p["part_number"] for p in products):
                notes.append(f"API do site encontrada ({urlsplit(endpoint).hostname}{path}, {method}): "
                             f"{len(products)} produto(s) lido(s).")
                return products[:limit]
    notes.append("O site carrega o conteúdo por API, mas nenhuma lista de produtos pública foi reconhecida.")
    return []


def json_or_none(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None
