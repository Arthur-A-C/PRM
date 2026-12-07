"""Produtos publicados como CARTÕES numa página de listagem, sem página própria (ex.: Neoyama, sites em Elementor).

Formato típico::

    <h2>MS-36-12</h2>
    <div>Tensão saída: 12,00 Vdc<br>Corrente: 3A<br>Potência: 36W<br>Marca: Andeli</div>

Regra determinística: um título curto com cara de código de modelo (letras e números) e, no mesmo bloco, pelo menos
duas linhas "Rótulo: valor". Só vale quando a página tem DOIS ou mais cartões assim (uma página de produto comum não é
confundida com listagem). Cada cartão vira um produto com a URL da listagem (``shared_page``: vários produtos por URL).
"""
import re

from app.services.radar_extract import canonical_url, clean, plain
from app.services.radar_page_specs import MAX_LABEL, SKIP_MARKERS, TreeParser, _annotate

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6", "strong", "b"}
BLOCKS = {"br", "p", "li", "div", "tr", "dd", "dt", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "ul", "ol"}
CODE = re.compile(r"^(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9./_+-]{1,38}[A-Za-z0-9)]$")
LINE = re.compile(r"^([^:]{2,%d}):\s*(.{1,500})$" % MAX_LABEL)
# Vários pares na mesma linha ("Tela: 4.3” Resolução: 320x240"): o rótulo começa com maiúscula e termina em ":".
INLINE_LABEL = re.compile(r"(?:^|(?<=\s))([A-ZÀ-Ý][A-Za-zÀ-ÿ0-9 ()/%.-]{1,40}?):\s+")
QUANTITY = re.compile(r"^\d+(?:[.,]\d+)?\s*[A-Za-z.\"”°]{1,5}$")   # 400w, 1.3N.m, 12V: grandeza, não código
BRAND_LABELS = {"marca", "brand", "fabricante", "manufacturer"}
NOT_BRAND = {"KIT", "KITS", "DRIVER", "DRIVERS", "MOTOR", "MOTORES", "SERVO", "SENSOR", "SENSORES", "MODULO", "MÓDULO", "FONTE",
             "CONJUNTO", "COMBO", "NOVO", "NEW", "LINHA", "SERIE", "SÉRIE", "SERIES", "MODELO", "MODEL", "TIPO", "IHM", "HMI",
             "CLP", "PLC", "CABO", "PAINEL", "REDUTOR"}
BUNDLE = {"KIT", "KITS", "CONJUNTO", "COMBO"}   # "KIT NEO-86CM120": o código é de um componente, não do kit
MIN_CARDS = 2
MAX_CARDS = 500


def _lines(node):
    """Texto do nó quebrado em linhas nos limites de bloco (<br>, <p>, <li>, <div>...), sem recursão."""
    lines, current, stack = [], [], [(node, False)]
    while stack:
        item, closing = stack.pop()
        if isinstance(item, str):
            current.append(item); continue
        if closing or item.tag in BLOCKS:
            text = clean(" ".join(current), 600)
            if text: lines.append(text)
            current = []
        if closing or item.tag in {"script", "style", "button", "nav", "footer", "form"}:
            continue
        stack.append((item, True))
        stack.extend((child, False) for child in reversed(item.children))
    text = clean(" ".join(current), 600)
    if text: lines.append(text)
    return lines


def _pairs(lines):
    found = {}
    for line in lines:
        labels = list(INLINE_LABEL.finditer(line))
        if len(labels) > 1 and labels[0].start() == 0:
            for index, match in enumerate(labels):
                end = labels[index + 1].start() if index + 1 < len(labels) else len(line)
                label, value = clean(match[1], MAX_LABEL), clean(line[match.end():end], 500)
                if value and label not in found: found[label] = value
            continue
        match = LINE.match(line)
        if match and re.search(r"[A-Za-zÀ-ÿ]", match[1]) and match[1].strip() not in found:
            found[clean(match[1], MAX_LABEL)] = clean(match[2], 500)
    return found


def _code_of(text):
    """Código do modelo dentro do título do cartão ("12N.m - ES-MH342120" -> "ES-MH342120"); "" se só há grandezas."""
    tokens = [t.strip(",;") for t in text.split()]
    codes = [t for t in tokens if CODE.match(t) and not QUANTITY.match(t)]
    return max(codes, key=len) if codes else ""


def _code_heading(node):
    """Título curto do cartão (até 6 palavras) com algo de modelo: código ("NI-3035-IE") ou grandeza ("Kit 1.3N.m")."""
    text = node.text.strip()
    if node.tag not in HEADINGS or not text or len(text) > 60 or len(text.split()) > 6 or text.endswith((".", "?", "!")):
        return ""
    return text if any(CODE.match(t.strip(",;")) for t in text.split()) else ""


def _skipped(node):
    if node.tag in {"html", "body", "main"}:   # classes do <body> (WordPress: "...-menu", "search") valem para a página toda
        return False
    marker = " ".join((node.attrs.get("class", ""), node.attrs.get("id", "")))
    return node.tag in {"nav", "header", "footer", "form"} or bool(SKIP_MARKERS.search(marker))


def listing_cards(url, body, source_company="", page_title=""):
    """Lista de produtos (dicts no formato de ``extract_product``) ou [] quando a página não tem cartões de produto."""
    parser = TreeParser()
    try:
        parser.feed(body[:3_000_000]); parser.close()
    except Exception:
        return []
    _annotate(parser.root)
    headings, stack = [], [parser.root]
    while stack:
        node = stack.pop()
        if node is not parser.root and _skipped(node):
            continue
        code = _code_heading(node)
        if code:
            headings.append((node, code))
            if len(headings) > MAX_CARDS: break     # página gigante: para de procurar (custo limitado)
            continue
        stack.extend(c for c in reversed(node.children) if not isinstance(c, str))
    # Quantos títulos de cartão há sob cada ancestral (até 4 níveis): calculado uma vez, sem varrer a lista por cartão.
    under = {}
    for heading, _ in headings:
        node = heading.parent
        for _ in range(4):
            if node is None: break
            under[id(node)] = under.get(id(node), 0) + 1
            node = node.parent
    cards, used = [], set()
    for heading, code in headings[:MAX_CARDS]:
        card = heading.parent
        # Sobe até o bloco que tem as linhas "Rótulo: valor" do mesmo cartão (no máximo 3 níveis, um código só).
        for _ in range(3):
            if card is None or card is parser.root: break
            specs = _pairs(_lines(card))
            others = under.get(id(card), 1) - 1
            if others: break
            if specs:
                if id(card) not in used:
                    used.add(id(card)); cards.append((code, specs))
                break
            card = card.parent
    # Página de produto comum não vira listagem: 3+ cartões, ou 2+ com pelo menos dois pares cada.
    if not (len(cards) >= 3 or (len(cards) >= MIN_CARDS and all(len(sp) >= 2 for _, sp in cards))):
        return []
    category = _page_category(url, page_title)
    products, seen = [], set()
    for heading, specs in cards:
        if heading.casefold() in seen: continue
        seen.add(heading.casefold())
        code = _code_of(heading)
        brand = next((v for k, v in specs.items() if plain(k) in BRAND_LABELS), "")
        first = heading.split()[0]
        if (not brand and code and first != code and first.isalpha() and first.isupper() and len(first) >= 2
                and first not in NOT_BRAND):
            brand = first                      # "PANASONIC CX-421-P", "NEO KJY08S-03PA"
        if first.upper() in BUNDLE:
            code = ""                          # o kit não herda o código do motor/driver que contém
        products.append({
            "title": clean(f"{category} {heading}" if category and heading.lower() not in category.lower() else heading, 500),
            "brand": clean(brand, 120), "manufacturer": "", "model": clean(heading, 240), "part_number": clean(code, 240),
            "category": clean(category, 240), "description": "", "image_url": "", "source_company": clean(source_company, 240),
            "source_url": canonical_url(url), "price": None, "currency": "", "brand_source": "pagina" if brand else "",
            "language": "", "specifications": specs, "shared_page": True})
    return products


def _inside(node, ancestor):
    while node is not None:
        if node is ancestor: return True
        node = node.parent
    return False


def _page_category(url, page_title):
    title = re.split(r"\s+[-|–—]\s+", page_title or "")[0].strip()
    if title: return clean(title, 120)
    from urllib.parse import unquote, urlsplit
    slug = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return clean(slug.replace("-", " ").replace("_", " ").title(), 120)
