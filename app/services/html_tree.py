"""Árvore HTML mínima e tolerante (somente stdlib) para os coletores de catálogo de fabricantes.

Não executa scripts, não resolve entidades externas e não baixa nada: só organiza o HTML já recebido em nós com
``tag``, ``attrs`` e filhos, com buscas simples por tag/classe/id e extração de texto e tabelas.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
SKIP_TEXT = frozenset("script style noscript template svg iframe".split())
BLOCK = frozenset("p div li tr td th dt dd h1 h2 h3 h4 h5 h6 br section article table ul ol header footer".split())
# Fechamento implícito mais comum em HTML real (p, li, td... sem tag de fechamento).
IMPLIED_CLOSE = {"p": {"p", "div", "ul", "ol", "table", "h1", "h2", "h3", "h4", "section"}, "li": {"li"}, "tr": {"tr"},
                 "td": {"td", "th", "tr"}, "th": {"td", "th", "tr"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"},
                 "option": {"option"}}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag, self.attrs, self.children, self.parent = tag, attrs or {}, [], parent

    # ------------------------------------------------------------------ navegação
    def iter(self):
        stack = [self]
        while stack:
            node = stack.pop()
            if isinstance(node, Node):
                yield node
                stack.extend(reversed(node.children))

    def classes(self):
        return set((self.attrs.get("class") or "").split())

    def find_all(self, tag=None, cls=None, id=None, attr=None):
        out = []
        for node in self.iter():
            if node is self: continue
            if tag and node.tag not in ((tag,) if isinstance(tag, str) else tag): continue
            if cls and not (cls in node.classes() if " " not in cls else set(cls.split()) <= node.classes()): continue
            if id and node.attrs.get("id") != id: continue
            if attr and not all(node.attrs.get(k) == v if v is not None else k in node.attrs for k, v in attr.items()): continue
            out.append(node)
        return out

    def find(self, tag=None, cls=None, id=None, attr=None):
        found = self.find_all(tag, cls, id, attr)
        return found[0] if found else None

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent

    # ------------------------------------------------------------------ conteúdo
    def text(self, sep=" "):
        parts = []

        def walk(node):
            for child in node.children:
                if isinstance(child, str):
                    parts.append(child)
                elif child.tag not in SKIP_TEXT:
                    if child.tag in BLOCK: parts.append(sep)
                    walk(child)
                    if child.tag in BLOCK: parts.append(sep)
        walk(self)
        value = "".join(parts)
        if sep == "\n":
            lines = [re.sub(r"[ \t\r\f\v ]+", " ", line).strip() for line in value.split("\n")]
            return "\n".join(line for line in lines if line)
        return re.sub(r"\s+", " ", value).strip()

    def links(self):
        return [a.attrs.get("href", "") for a in self.find_all("a") if a.attrs.get("href")]

    def __repr__(self):
        return f"<{self.tag} {self.attrs.get('class', '')}>"


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.current = self.root

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        closes = IMPLIED_CLOSE.get(tag)
        if closes:
            for node in [self.current, *self.current.ancestors()]:
                if node.tag in {"table", "ul", "ol", "dl", "body", "#document"} and node.tag != tag: break
                if node.tag in closes and node.tag == tag or (tag in {"td", "th"} and node.tag in {"td", "th"}):
                    self.current = node.parent or self.root
                    break
        node = Node(tag, {str(k).lower(): (v or "") for k, v in attrs}, self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        node = Node(tag.lower(), {str(k).lower(): (v or "") for k, v in attrs}, self.current)
        self.current.children.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in VOID: return
        for node in [self.current, *self.current.ancestors()]:
            if node.tag == tag:
                self.current = node.parent or self.root
                return

    def handle_data(self, data):
        if data:
            self.current.children.append(data)


def parse(html, limit=4_000_000):
    builder = _Builder()
    try:
        builder.feed((html or "")[:limit]); builder.close()
    except Exception:          # HTML de terceiros: o que já foi lido continua válido
        pass
    return builder.root


def table_rows(table):
    """Linhas da tabela como listas de textos de célula (respeita ``colspan`` repetindo o valor)."""
    rows = []
    for tr in table.find_all("tr"):
        if any(a.tag == "table" and a is not table for a in tr.ancestors() if a is not table and a.tag == "table"):
            continue                # linha de tabela aninhada
        cells = []
        for cell in tr.children:
            if isinstance(cell, Node) and cell.tag in {"td", "th"}:
                span = cell.attrs.get("colspan", "1")
                count = int(span) if span.isdigit() and 0 < int(span) < 30 else 1
                cells.extend([cell.text()] * count)
        if any(cells): rows.append(cells)
    return rows
