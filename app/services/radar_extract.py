"""Deterministic extraction of verifiable product metadata from untrusted public HTML."""
import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from app.services.refined_catalog import plain
from app.services.radar_compare import NOT_A_CODE, family_in_title, identifier_strength, is_family_code

TRACKING = {"fbclid", "gclid", "msclkid", "ref", "source"}
PRODUCT_HINT = re.compile(r"produto|product|item|catalog|catalogo|loja|shop|p/|sku", re.I)
ELECTRICAL_SPEC = re.compile(r"^\d+(?:[.,]\d+)?(?:V|VAC|VCC|VDC|A|MA|W|KW|CV|HZ|MM|CM|M|KG)$", re.I)
# Siemens MLFB (6ES7 216-2AD23-0XB0, 6SE6420-2UC22-2BA1, 6AV2 123 2GB03 0AX0, 6ES72162AD230XB0).
SIEMENS_MLFB = re.compile(r"(?<![A-Z0-9])([36][A-Z]{2}\d)[ -]?(\d{3,4})[ -]?(\d[A-Z0-9]{4})[ -]?(\d[A-Z0-9]{3})(?![A-Z0-9])")
# Manufacturer names recognised in titles when JSON-LD has no brand: (plain-text pattern, display name).
KNOWN_BRANDS = tuple((re.compile(rf"(?<![a-z0-9]){p}(?![a-z0-9])"), name) for p, name in (
    (r"allen bradley", "Allen Bradley"), (r"rockwell", "Rockwell"), (r"phoenix contact", "Phoenix Contact"),
    (r"schneider", "Schneider Electric"), (r"pepperl fuchs", "Pepperl+Fuchs"), (r"endress hauser", "Endress+Hauser"),
    (r"siemens", "Siemens"), (r"weg", "WEG"), (r"abb", "ABB"), (r"yokogawa", "Yokogawa"), (r"novus", "Novus"),
    (r"weidmuller", "Weidmüller"), (r"omron", "Omron"), (r"mitsubishi", "Mitsubishi Electric"), (r"festo", "Festo"),
    (r"balluff", "Balluff"), (r"ifm", "ifm"), (r"baumer", "Baumer"), (r"murrelektronik", "Murrelektronik"),
    (r"murrplastik", "Murrplastik"), (r"danfoss", "Danfoss"), (r"eaton", "Eaton"), (r"legrand", "Legrand"),
    (r"metaltex", "Metaltex"), (r"finder", "Finder"), (r"turck", "Turck"), (r"keyence", "Keyence"),
    (r"beckhoff", "Beckhoff"), (r"lenze", "Lenze"), (r"hitachi", "Hitachi"), (r"wika", "WIKA"),
    (r"honeywell", "Honeywell"), (r"emerson", "Emerson"), (r"unitronics", "Unitronics"), (r"altus", "Altus"),
    (r"sick", "SICK"), (r"atos", "Atos"),
))


DESCRIPTION_LIMIT = 50_000   # descrição inteira (antes 2.000 caracteres: textos longos chegavam cortados)
GENERIC_PATH = {"products", "product", "produtos", "produto", "p", "shop", "loja", "catalog", "catalogo", "item", "itens",
                "collections", "category", "categoria", "categorias", "en", "pt", "pt-br", "es"}


def clean(value, limit=500):
    value = html.unescape(str(value or ""))
    return re.sub(r"\s+", " ", value).strip()[:limit]


def clean_text(value, limit=2000):
    """Like ``clean`` but drops HTML markup that some JSON-LD descriptions carry (``<p>...</p>``)."""
    return clean(re.sub(r"<[^>]*>", " ", html.unescape(str(value or ""))), limit)


def canonical_url(raw, base=""):
    value = urljoin(base, clean(raw, 2000))
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return ""
    try:
        host = parts.hostname.encode("idna").decode("ascii").lower()
        port = parts.port
    except (UnicodeError, ValueError):
        return ""
    netloc = host if not port or port in {80, 443} else f"{host}:{port}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    return urlunsplit((parts.scheme.lower(), netloc, path, urlencode(query), ""))[:1500]


class ProductHTMLParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "iframe", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta, self.links, self.jsonld, self.text = {}, [], [], []
        self.title, self.h1, self._capture, self._buffer, self._skip, self._jsonld = "", "", "", [], 0, None
        self.lang = ""

    def handle_starttag(self, tag, attrs):
        values = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "html" and not self.lang:
            self.lang = clean(values.get("lang", ""), 20)
        if tag == "script" and "ld+json" in values.get("type", "").lower():
            self._jsonld = []
        if tag in self.SKIP:
            self._skip += 1
        if tag in {"title", "h1"} and not self._skip:
            self._capture, self._buffer = tag, []
        if tag == "meta" and values.get("content"):
            key = (values.get("property") or values.get("name") or values.get("itemprop") or "").lower()
            if key:
                self.meta[key] = clean(values["content"], DESCRIPTION_LIMIT)
        if tag == "a" and values.get("href"):
            self.links.append(values["href"][:2000])
        if tag in {"td", "th", "dt", "dd", "li", "p"} and not self._skip:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag == "script" and self._jsonld is not None:
            self.jsonld.append("".join(self._jsonld)[:500000])
            self._jsonld = None
        if tag == self._capture:
            value = clean("".join(self._buffer), 500)
            if tag == "title": self.title = value
            elif tag == "h1" and not self.h1: self.h1 = value
            self._capture, self._buffer = "", []
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._jsonld is not None:
            self._jsonld.append(data)
        elif not self._skip:
            if self._capture: self._buffer.append(data)
            self.text.append(data)


def _types(node):
    value = node.get("@type", []) if isinstance(node, dict) else []
    return {str(x).lower() for x in (value if isinstance(value, list) else [value])}


def product_nodes(blocks):
    found = []
    def walk(node, depth=0):
        if depth > 12: return
        if isinstance(node, list):
            for child in node[:200]: walk(child, depth + 1)
        elif isinstance(node, dict):
            if "product" in _types(node): found.append(node)
            for key in ("@graph", "mainEntity", "itemListElement", "item", "subjectOf"):
                if key in node: walk(node[key], depth + 1)
    for raw in blocks[:30]:
        try: walk(json.loads(raw))
        except (ValueError, TypeError, RecursionError): continue
    return found[:20]


def _named(value):
    if isinstance(value, dict): return clean(value.get("name") or value.get("legalName"), 200)
    if isinstance(value, list): return _named(value[0]) if value else ""
    return clean(value, 200)


def _image(value, base):
    if isinstance(value, list): value = value[0] if value else ""
    if isinstance(value, dict): value = value.get("url") or value.get("contentUrl") or ""
    return canonical_url(value, base)


def _offer(node):
    offers = node.get("offers") or {}
    if isinstance(offers, list): offers = offers[0] if offers else {}
    if not isinstance(offers, dict): return None, "BRL"
    raw = offers.get("price") or offers.get("lowPrice")
    try:
        text = re.sub(r"[^0-9,.-]", "", str(raw or ""))
        if "," in text and "." in text:
            text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
        elif "," in text:
            text = text.replace(".", "").replace(",", ".")
        price = Decimal(text) if text else None
        if price is not None and (price < 0 or not price.is_finite()): price = None
    except (InvalidOperation, ValueError): price = None
    return price, clean(offers.get("priceCurrency") or "BRL", 10).upper()


def _specifications(node):
    specs = {}
    values = node.get("additionalProperty") or []
    if isinstance(values, dict): values = [values]
    for entry in values[:80]:
        if not isinstance(entry, dict): continue
        key, value = clean(entry.get("name"), 120), clean(entry.get("value"), 500)
        if key and value and key not in specs: specs[key] = value
    return specs


def _title_part_number(title):
    """Finds a manufacturer-like code in a title without treating a numeric shop SKU as an MPN."""
    upper = clean(title, 500).upper()
    mlfb = SIEMENS_MLFB.search(upper)
    if mlfb:
        return mlfb.group(0)
    words = re.findall(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*", upper)
    candidates = []

    def score(value):
        compact = re.sub(r"[^A-Z0-9]", "", value)
        if len(compact) < 5 or not re.search(r"[A-Z]", compact) or not re.search(r"\d", compact):
            return -1
        # "24VCC", "100-240VAC" and ratios such as "1200A/5A" describe ratings, not manufacturer codes.
        if NOT_A_CODE.fullmatch(value.replace(" ", "")) or all(
                ELECTRICAL_SPEC.fullmatch(part) or part.isdigit() for part in re.split(r"[/ -]", value) if part):
            return -1
        transitions = len(re.findall(r"(?<=[A-Z])(?=\d)|(?<=\d)(?=[A-Z])", compact))
        return (4 if "-" in value or "/" in value else 0) + min(len(compact) // 4, 4) + min(transitions, 3)

    for index, word in enumerate(words):
        value_score = score(word)
        if value_score >= 0:
            candidates.append((value_score, len(word), word))
        prefix_code = (3 <= len(word) <= 6 and word.isalnum()
                       and any(ch.isalpha() for ch in word) and any(ch.isdigit() for ch in word)
                       and not ELECTRICAL_SPEC.fullmatch(word))
        if index + 1 < len(words) and prefix_code:
            combined = f"{word} {words[index + 1]}"
            combined_score = score(combined)
            if combined_score >= 0 and ("-" in words[index + 1] or "/" in words[index + 1]):
                candidates.append((combined_score + 3, len(combined), combined))
    return max(candidates, default=(-1, 0, ""))[2]


def infer_brand(title, source_company=""):
    """Manufacturer named in the title, ignoring words that belong to the reseller's own name."""
    text, seller = plain(title), plain(source_company)
    for pattern, name in KNOWN_BRANDS:
        if pattern.search(text) and not pattern.search(seller):
            return name
    return ""


def extract_product(url, body, source_company=""):
    """Returns one product for a product-detail page, or None when evidence is insufficient."""
    parser = ProductHTMLParser()
    try:
        parser.feed(body[:2_000_000]); parser.close()
    except Exception:
        pass
    nodes = product_nodes(parser.jsonld)
    node = nodes[0] if nodes else {}
    title = clean(node.get("name") or parser.meta.get("og:title") or parser.h1 or parser.title, 500)
    title, site_brand = _split_site_name(title, url)
    if _is_site_name(title, url):
        # og:title só com o nome do site ("CIMON"): usa o título da aba ou o h1, sem o sufixo do site.
        for alternative in (parser.title, parser.h1):
            candidate, suffix = _split_site_name(clean(alternative, 500), url)
            if candidate and not _is_site_name(candidate, url):
                title, site_brand = candidate, site_brand or suffix or clean(title, 120)
                break
    descriptions = [clean_text(v, DESCRIPTION_LIMIT) for v in (node.get("description"), parser.meta.get("og:description"),
                                                                 parser.meta.get("description"))]
    description = max(descriptions, key=len)   # o texto mais completo entre JSON-LD e metadados
    brand = _named(node.get("brand"))
    manufacturer = _named(node.get("manufacturer"))
    model = clean(node.get("model"), 240)
    schema_mpn = clean(node.get("mpn"), 240)
    seller_sku = clean(node.get("sku"), 240)
    url_code = _url_part_number(url, " ".join(parser.text), title)
    # Código estruturado na URL ("CM-eXT2-07-C-DF") vence o título; um slug simples ("cpu226") só entra sem código no título.
    title_part = (url_code if re.search(r"[-.]", url_code) and len(url_code) >= 8 else "") or _title_part_number(title) or url_code
    strong_sku = seller_sku if re.search(r"[A-Za-z]", seller_sku) and re.search(r"\d", seller_sku) else ""
    # A product line ("S7-1200", "CFW500") is not an orderable code: keep it as model, never as part number.
    codes = [code for code in (schema_mpn, title_part, strong_sku) if code]
    family = next((code if is_family_code(code) else family_in_title(code, title) for code in codes
                   if is_family_code(code) or family_in_title(code, title)), "")
    part_number = next((code for code in codes if not is_family_code(code) and not family_in_title(code, title)), "")
    if family and not model:
        model = family
    brand_source = "jsonld" if brand or manufacturer else ""
    if not brand and not manufacturer:
        brand = infer_brand(title, source_company)
        brand_source = "title" if brand else ""
    if not brand and not manufacturer and site_brand and not nodes:
        brand, brand_source = site_brand, "site"     # site do próprio fabricante: "Produto - CIMON"
    from app.services.radar_page_specs import html_breadcrumb, html_specifications
    try:   # HTML público e não confiável: qualquer falha do leitor de ficha vira "sem ficha", nunca derruba a coleta
        page_specs, breadcrumb = html_specifications(body), html_breadcrumb(body)
    except Exception:
        page_specs, breadcrumb = {}, []
    category = clean(node.get("category"), 240) or _category(url, breadcrumb, title)
    image = _image(node.get("image"), url) or canonical_url(parser.meta.get("og:image"), url)
    if image == canonical_url(url):
        image = ""
    price, currency = _offer(node)
    specs = _specifications(node)
    for key, value in page_specs.items():   # ficha técnica da página (tabelas, listas, linhas de div)
        specs.setdefault(key, value)
    # Página de série/categoria (aponta para várias páginas abaixo dela, sem JSON-LD de produto) não é um produto.
    own = urlsplit(url).path.rstrip("/") + "/"
    children = {canonical_url(link, url) for link in parser.links} if own != "/" else set()
    if not nodes and sum(urlsplit(u).path.startswith(own) and len(urlsplit(u).path) > len(own) for u in children if u) >= 3:
        return None
    verified = bool(nodes) or bool(part_number or model or specs or price is not None)
    if not title or not verified or (not nodes and not PRODUCT_HINT.search(url)):
        return None
    return {"title": title, "brand": brand, "manufacturer": manufacturer, "model": model,
            "part_number": part_number, "category": category, "description": description,
            "image_url": image, "source_company": clean(source_company, 240),
            "source_url": canonical_url(url), "price": price, "currency": currency, "brand_source": brand_source,
            "language": parser.lang,
            "specifications": specs}


def _split_site_name(title, url):
    """ "7-inch eXT2 HMI - CIMON" -> ("7-inch eXT2 HMI", "CIMON") quando o sufixo é o nome do site (domínio)."""
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    label = plain(host.split(".")[0]) if host else ""
    match = re.match(r"^(.*\S)\s+[-|–—]\s+([^-|–—]{2,60})$", title or "")
    if label and match and plain(match[2]).replace(" ", "") == label.replace(" ", ""):
        return match[1], clean(match[2], 120)
    return title, ""


def _is_site_name(title, url):
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return bool(title and host and plain(title).replace(" ", "") == plain(host.split(".")[0]).replace(" ", ""))


def _url_part_number(url, visible_text, title):
    """Código do modelo no fim da URL ("/ext2/CM-eXT2-07-C-DF") quando ele também aparece no texto visível da página."""
    slug = clean(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1], 120)
    if not (6 <= len(slug) <= 60 and re.search(r"[A-Za-z]", slug) and re.search(r"\d", slug)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", slug)):
        return ""
    if slug == slug.lower() and slug.count("-") >= 3:
        return ""   # "em123-8di-24v-8do-relay": slug feito do título, não é código
    haystack = (visible_text + " " + (title or "")).lower()
    return slug if slug.lower() in haystack else ""


def _category(url, breadcrumb, title):
    """Categoria pela trilha de navegação; sem ela, pelas pastas da URL ("/products/hmi/ext2/X" -> "hmi > ext2")."""
    trail = [x for x in breadcrumb if plain(x) not in {"home", "inicio", "pagina inicial"} and x != title]
    if trail and plain(trail[-1]) and plain(trail[-1]) in plain(title or ""):
        trail = trail[:-1]
    if trail:
        return clean(" > ".join(trail), 240)
    parts = [p for p in urlsplit(url).path.strip("/").split("/")[:-1] if p and p.lower() not in GENERIC_PATH]
    return clean(" > ".join(parts[-3:]), 240)


def _key(identity):
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def legacy_canonical_key(product):
    """Chave usada até 04/11/2026 (marca + código como digitado). Só para localizar produtos já gravados."""
    brand = plain(product.get("brand") or product.get("manufacturer") or "")
    part = plain(product.get("part_number") or "")
    model = plain(product.get("model") or "")
    if part: identity = f"part:{brand}:{part}"
    elif model and brand: identity = f"model:{brand}:{model}"
    else: identity = "url:" + canonical_url(product.get("source_url", ""))
    return _key(identity)


def product_brand(product):
    return plain(product.get("brand") or product.get("manufacturer") or "")


def brands_conflict(first, second):
    """Marcas explícitas diferentes ("Schneider" × "Siemens"); "Schneider" × "Schneider Electric" não conflita."""
    a, b = plain(first or ""), plain(second or "")
    return bool(a and b and a not in b and b not in a)


def canonical_key(product, *, brand_scoped=False):
    """Identidade do produto entre fornecedores.

    - Código forte do fabricante (ex.: XB5AG03, 6ES7214-1AG40-0XB0): basta o código, compactado ("XB5AG-03" =
      "xb5ag03"), para agrupar lojas que escrevem a marca de formas diferentes ou não a informam.
    - Código curto: código + marca.
    - Processador, capacidade, IP ou grandezas ("I5-1235U", "128GB") não identificam produto: caem para modelo/URL,
      para que produtos diferentes de fabricantes diferentes nunca sejam fundidos.
    ``brand_scoped`` força marca + código (usado quando duas marcas explícitas diferentes têm o mesmo código)."""
    brand, raw_part = product_brand(product), str(product.get("part_number") or "")
    part = re.sub(r"[^a-z0-9]", "", plain(raw_part))
    strength = identifier_strength(raw_part, product.get("title") or "") if part else ""
    model = plain(product.get("model") or "")
    if part and strength == "strong" and not brand_scoped: identity = f"part:*:{part}"
    elif part and strength: identity = f"part:{brand}:{part}"
    elif model and brand: identity = f"model:{brand}:{model}"
    elif model and product.get("shared_page"):
        # Vários produtos na mesma URL (cartões de listagem, API do site) sem marca nem código forte: o modelo dentro do
        # site separa um do outro (sem isso todos virariam um produto só, identificado pela URL).
        identity = f"model:site:{site_of(product.get('source_url', ''))}:{model}"
    else: identity = "url:" + canonical_url(product.get("source_url", ""))
    return _key(identity)


def site_of(url):
    return (urlsplit(url or "").hostname or "").lower().removeprefix("www.")


def matches_criteria(product, criteria):
    terms = [criteria.get(k, "") for k in ("segment", "category", "keyword", "brand")]
    terms = [plain(x) for x in terms if clean(x)]
    haystack = plain(" ".join(str(product.get(k, "")) for k in
                               ("title", "brand", "manufacturer", "model", "part_number", "category", "description")))
    if not terms:
        catalog_terms = [plain(x) for x in criteria.get("catalog_terms", []) if clean(x)]
        return not catalog_terms or any(term in haystack for term in catalog_terms)
    return all(term in haystack for term in terms)


def page_links(url, body):
    parser = ProductHTMLParser()
    try: parser.feed(body[:2_000_000]); parser.close()
    except Exception: pass
    seen = set()
    for raw in parser.links:
        value = canonical_url(raw, url)
        if value and value not in seen:
            seen.add(value); yield value
