"""Especificações e trilha de navegação lidas do HTML público de uma página de produto (sem executar scripts).

Muitos sites não publicam JSON-LD com ``additionalProperty``: a ficha técnica fica em tabelas (``<tr><th>Rótulo</th>
<td>Valor</td>``), listas de definição (``<dt>``/``<dd>``), linhas de ``<div>``/``<span>`` com rótulo e valor (ex.: CIMON,
sites em React/Next) ou itens "Rótulo: valor". Este módulo lê esses formatos de forma determinística.

Fora: navegação, cabeçalho, rodapé, formulários e blocos com links (cartões de outros produtos, downloads de
documentos). Fotos e documentos nunca são baixados.
"""
import html
import re
from html.parser import HTMLParser

MAX_SPECS = 300
MAX_LABEL = 80
MAX_VALUE = 2000
SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template", "head", "button", "select", "option", "nav",
             "header", "footer", "form"}
SKIP_WORDS = ("nav", "navbar", "menu", "footer", "breadcrumb", "cookie", "newsletter", "cart", "login", "modal", "related",
              "recommend", "filter", "search", "share")
# "site-footer", "nav_menu" e também nomes em CamelCase de componentes ("ProductFilter-module__x").
SKIP_MARKERS = re.compile(r"(?:^|[\s_-])(?:%s)(?:$|[\s_-])|(?:%s)(?![a-z])" % (
    "|".join(SKIP_WORDS), "|".join(w.capitalize() for w in SKIP_WORDS)), 0)
STOP_LABELS = {"anterior", "proximo", "próximo", "previous", "next", "voltar", "back", "leia mais", "read more"}
STOP_VALUES = {"print", "share", "imprimir", "compartilhar", "download", "baixar", "compare", "comparar", "ver mais", "see more"}
CODE_LIKE = re.compile(r"^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9]+(?:[-./][A-Za-z0-9]+){1,}$")
LEAF_LIMIT = 8   # rótulo e valor são blocos simples; um bloco com muitas subpartes é uma seção, não um valor
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
BREADCRUMB = re.compile(r"breadcrumb", re.I)


MAX_DEPTH = 120       # HTML hostil (aninhamento profundo) não estoura a pilha: elementos mais fundos são achatados
MAX_NODES = 30_000    # e páginas gigantes param de crescer a árvore (custo linear e limitado)
TEXT_KEEP = MAX_VALUE + 100


class Node:
    __slots__ = ("tag", "attrs", "children", "parent", "depth", "text", "link", "size")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children = tag, attrs, parent, []
        self.depth = parent.depth + 1 if parent is not None else 0
        self.text, self.link, self.size = "", False, 0


class TreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root", {}, None)
        self.current = self.root
        self.skip, self.count, self.flattened = 0, 0, 0

    def handle_starttag(self, tag, attrs):
        if self.skip or tag in {"script", "style", "noscript", "svg", "template", "head", "title"}:
            if tag not in VOID: self.skip += 1
            return
        if self.current.depth >= MAX_DEPTH or self.count >= MAX_NODES:
            if tag not in VOID: self.flattened += 1     # sem nó novo: o texto vai para o elemento atual
            return
        self.count += 1
        node = Node(tag, {str(k).lower(): (v or "") for k, v in attrs}, self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        if not self.skip and self.current.depth < MAX_DEPTH and self.count < MAX_NODES:
            self.count += 1
            self.current.children.append(Node(tag, {str(k).lower(): (v or "") for k, v in attrs}, self.current))

    def handle_endtag(self, tag):
        if self.skip:
            if tag not in VOID: self.skip -= 1
            return
        if self.flattened:
            self.flattened -= 1
            return
        node = self.current
        while node is not self.root and node.tag != tag:   # HTML mal fechado: sobe até a tag correspondente
            node = node.parent
        if node is not self.root:
            self.current = node.parent

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.current.children.append(data)


def _clean(value, limit):
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()[:limit]


def _annotate(root):
    """Texto, presença de link e tamanho de cada nó, calculados uma vez de baixo para cima (sem recursão)."""
    order, stack = [], [root]
    while stack:
        node = stack.pop()
        order.append(node)
        stack.extend(c for c in node.children if not isinstance(c, str))
    for node in reversed(order):
        parts, length, link, size = [], 0, node.tag == "a", 0
        for child in node.children:
            if isinstance(child, str):
                piece = child
            else:
                size += 1 + child.size
                link = link or child.link
                if child.tag in SKIP_TAGS:
                    continue
                piece = (" " + child.text) if child.tag in {"br", "li", "p", "div"} else child.text
            if length < TEXT_KEEP:
                parts.append(piece); length += len(piece) + 1
        node.text, node.link, node.size = _clean(" ".join(parts), TEXT_KEEP), link, size


def text_of(node, limit=MAX_VALUE):
    return node.text[:limit]


def _elements(node):
    return [c for c in node.children if not isinstance(c, str)]


def _has_link(node):
    return node.link


def _skipped(node):
    marker = " ".join((node.attrs.get("class", ""), node.attrs.get("id", ""), node.attrs.get("role", ""),
                       node.attrs.get("aria-label", "")))
    return node.tag in SKIP_TAGS or bool(SKIP_MARKERS.search(marker))


def _label_ok(label, value):
    return (label and value and label != value and len(label) <= MAX_LABEL and re.match(r"[A-Za-zÀ-ÿ]", label)
            and not label.endswith((".", "!", "?")) and len(label.split()) <= 10
            and value.casefold() not in STOP_VALUES and not CODE_LIKE.match(label)   # código = cartão de outro produto
            and label.casefold() not in STOP_LABELS                                  # navegação entre posts do blog
            and not set(re.findall(r"[a-z]+", label.casefold())) & set(SKIP_WORDS))   # "Product Filter", "Share"


def _size(node):
    return node.size


def html_specifications(body):
    """Pares rótulo → valor da ficha técnica, na ordem da página (o primeiro valor de cada rótulo vale)."""
    parser = TreeParser()
    try:
        parser.feed(body[:3_000_000]); parser.close()
    except Exception:
        pass
    _annotate(parser.root)
    specs = {}

    def add(label, value):
        label, value = _clean(label, MAX_LABEL + 1).rstrip(":").strip(), _clean(value, MAX_VALUE)
        if _label_ok(label, value) and label not in specs and len(specs) < MAX_SPECS:
            specs[label] = value

    def walk(node):
        if len(specs) >= MAX_SPECS or _skipped(node):
            return
        kids = _elements(node)
        if node.tag == "tr":
            cells = [c for c in kids if c.tag in ("th", "td")]
            if len(cells) == 2 and not _has_link(node):
                add(text_of(cells[0]), text_of(cells[1]))
            return
        if node.tag == "dl":
            label = None
            for child in kids:
                if child.tag == "dt": label = text_of(child)
                elif child.tag == "dd" and label: add(label, text_of(child)); label = None
            return
        texts = [c for c in kids if text_of(c, 200)]
        loose = [c for c in node.children if isinstance(c, str) and c.strip()]
        # Linha de div/span: exatamente dois blocos com texto (rótulo curto + valor), sem links (cartões, downloads).
        if (node.tag not in ("root", "html", "body", "main", "ul", "ol", "table", "tbody", "thead") and len(texts) == 2 and not loose and not _has_link(node)
                and _size(texts[0]) <= 2 and _size(texts[1]) <= LEAF_LIMIT):
            label, value = text_of(texts[0]), text_of(texts[1])
            if _label_ok(label, value) and len(label) < len(value) + 60:
                add(label, value)
                return
        if node.tag == "li" and not _has_link(node):
            match = re.match(r"^([^:]{2,%d}):\s*(.+)$" % MAX_LABEL, text_of(node))
            if match:
                add(match[1], match[2])
                return
        for child in kids:
            walk(child)

    walk(parser.root)
    return specs


def html_breadcrumb(body):
    """Trilha de navegação (ex.: "Produtos > HMI > eXT2"), sem a página atual quando ela repete o título."""
    parser = TreeParser()
    try:
        parser.feed(body[:3_000_000]); parser.close()
    except Exception:
        return []
    _annotate(parser.root)
    found = []

    def walk(node):
        if found: return
        marker = " ".join((node.attrs.get("class", ""), node.attrs.get("id", ""), node.attrs.get("aria-label", "")))
        if node.tag != "root" and BREADCRUMB.search(marker):
            items = [text_of(c, 120) for c in _iter(node) if c.tag in ("a", "span", "li") and not _elements(c)]
            found.extend(x for x in dict.fromkeys(items) if x and x not in {">", "/", "›", "»"})
            return
        for child in _elements(node):
            walk(child)
    walk(parser.root)
    return found[:8]


def _iter(node):
    for child in _elements(node):
        yield child
        yield from _iter(child)
