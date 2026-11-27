"""Diagnóstico dos campos protegidos: qual campo divergiu desde a prévia e se a diferença é real ou só de formato.

Nunca expõe valores (preço, estoque, textos): só o nome do campo, um rótulo em português e o tipo da diferença.

* "real": o valor mudou de fato (ex.: estoque 0 → 5, gerenciar estoque desligado → ligado). Bloqueia o envio.
* "format": o mesmo valor escrito de outro jeito ("10" e "10.00", "" e null em preço, \r\n e \n, entidades HTML,
  ordem de termos, ID de metadado recriado com o mesmo valor). Não bloqueia, mas fica registrado na auditoria.
"""
from __future__ import annotations

import html
import json
import re
from decimal import Decimal, InvalidOperation

LABELS = {
    "manage_stock": ("Estoque", "Gerenciar estoque"), "stock_quantity": ("Estoque", "Quantidade em estoque"),
    "stock_status": ("Estoque", "Situação do estoque"), "backorders": ("Estoque", "Encomendas"),
    "sold_individually": ("Estoque", "Vendido individualmente"),
    "regular_price": ("Preço", "Preço"), "sale_price": ("Preço", "Preço promocional"),
    "date_on_sale_from": ("Preço", "Início da promoção"), "date_on_sale_to": ("Preço", "Fim da promoção"),
    "date_on_sale_from_gmt": ("Preço", "Início da promoção (GMT)"), "date_on_sale_to_gmt": ("Preço", "Fim da promoção (GMT)"),
    "tax_status": ("Preço", "Situação fiscal"), "tax_class": ("Preço", "Classe de imposto"),
    "name": ("Identificação", "Nome"), "slug": ("Identificação", "Slug"), "type": ("Identificação", "Tipo"),
    "global_unique_id": ("Identificação", "GTIN/EAN"), "parent_id": ("Identificação", "Produto pai"),
    "status": ("Status", "Status de publicação"), "featured": ("Status", "Destaque"),
    "catalog_visibility": ("Status", "Visibilidade no catálogo"), "reviews_allowed": ("Status", "Avaliações"),
    "menu_order": ("Status", "Ordem no menu"),
    "description": ("Conteúdo", "Descrição"), "short_description": ("Conteúdo", "Descrição curta"),
    "purchase_note": ("Conteúdo", "Nota de compra"), "external_url": ("Conteúdo", "URL externa"),
    "button_text": ("Conteúdo", "Texto do botão"),
    "categories": ("Catálogo", "Categorias"), "tags": ("Catálogo", "Tags"), "brands": ("Catálogo", "Marcas"),
    "attributes": ("Catálogo", "Atributos"), "default_attributes": ("Catálogo", "Atributos padrão"),
    "upsell_ids": ("Catálogo", "Upsells"), "cross_sell_ids": ("Catálogo", "Vendas cruzadas"),
    "grouped_products": ("Catálogo", "Produtos agrupados"),
    "weight": ("Logística", "Peso"), "dimensions": ("Logística", "Dimensões"), "shipping_class": ("Logística", "Classe de entrega"),
    "virtual": ("Logística", "Virtual"), "downloadable": ("Downloads", "Baixável"), "downloads": ("Downloads", "Downloads"),
    "download_limit": ("Downloads", "Limite de downloads"), "download_expiry": ("Downloads", "Validade do download"),
}
NUMERIC = {"regular_price", "sale_price", "stock_quantity", "weight", "menu_order", "download_limit", "download_expiry",
           "parent_id"}
EMPTY_IS_NULL = {"regular_price", "sale_price", "weight", "date_on_sale_from", "date_on_sale_to", "date_on_sale_from_gmt",
                 "date_on_sale_to_gmt", "global_unique_id", "external_url", "button_text", "purchase_note",
                 "short_description", "description", "shipping_class", "tax_class"}
TERMS = {"categories", "tags", "brands"}


def label(field):
    if field.startswith("meta:"):
        return "Metadados", "Metadado " + field[5:]
    return LABELS.get(field, ("Outros", field))


def _number(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)) or (isinstance(value, str) and value.strip()):
        try:
            return Decimal(str(value).strip()).normalize()
        except InvalidOperation:
            return value
    return value


def _text(value):
    if not isinstance(value, str):
        return value
    value = html.unescape(value).replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    return " ".join(value.split())


def _bool(value):
    if isinstance(value, str) and value.lower() in {"true", "false", "yes", "no", "1", "0"}:
        return value.lower() in {"true", "yes", "1"}
    return value


def _deep(value):
    """Normaliza recursivamente valores livres (metadados, atributos, dimensões)."""
    if isinstance(value, dict):
        return {k: _deep(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_deep(v) for v in value]
    if isinstance(value, str):
        number = _number(value)
        return str(number) if isinstance(number, Decimal) else _text(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(_number(value))
    return value


def normalize(field, value):
    if field in EMPTY_IS_NULL and value in ("", None):
        return None
    if field in NUMERIC:
        return str(_number(value)) if isinstance(_number(value), Decimal) else _number(value)
    if field in TERMS and isinstance(value, list):
        ids = [t.get("id") for t in value if isinstance(t, dict)]
        if ids and all(type(i) is int for i in ids):
            return sorted(ids)
        return sorted(json.dumps(_deep(t), sort_keys=True, ensure_ascii=False) for t in value)
    if isinstance(value, str):
        return _bool(_text(value)) if field in {"manage_stock", "featured", "virtual", "downloadable", "reviews_allowed",
                                                 "sold_individually"} else _text(value)
    return _deep(value)


def _meta_map(items):
    grouped = {}
    for item in items or []:
        if isinstance(item, dict):
            grouped.setdefault(str(item.get("key")), []).append(item)
    return grouped


def diff(before, after):
    """Compara _protected_fields(prévia) com _protected_fields(atual). Lista vazia = idênticos."""
    result = []
    for field in sorted(set(before) | set(after)):
        if field == "other_meta_data":
            continue
        old, new = before.get(field), after.get(field)
        if old == new:
            continue
        kind = "format" if normalize(field, old) == normalize(field, new) else "real"
        group, name = label(field)
        result.append({"field": field, "group": group, "label": name, "kind": kind})
    old_meta, new_meta = _meta_map(before.get("other_meta_data")), _meta_map(after.get("other_meta_data"))
    for key in sorted(set(old_meta) | set(new_meta)):
        old, new = old_meta.get(key, []), new_meta.get(key, [])
        if old == new:
            continue
        values = lambda rows: [_deep(r.get("value")) for r in rows]
        kind = "format" if old and new and values(old) == values(new) else "real"
        group, name = label("meta:" + key)
        result.append({"field": "meta:" + key, "group": group, "label": name, "kind": kind})
    return result


def real(changes):
    return [c for c in changes if c["kind"] == "real"]


def describe(changes):
    """Texto curto sem valores: 'Estoque (Gerenciar estoque, Quantidade em estoque); Preço (Preço)'."""
    groups = {}
    for change in changes:
        groups.setdefault(change["group"], []).append(change["label"])
    text = "; ".join(f"{group} ({', '.join(dict.fromkeys(names))})" for group, names in groups.items())
    return text if len(text) <= 160 else text[:157] + "…"


class ProtectedFieldsChanged(ValueError):
    """Alteração real em campo protegido desde a prévia: nada foi enviado."""
    kind = "protected_changed"

    def __init__(self, changes, *, during_upload=False):
        self.changes = real(changes) or changes
        self.during_upload = during_upload
        head = "Alteração concorrente real durante o envio" if during_upload else "Produto alterado na loja desde a prévia"
        text = describe(self.changes) if self.changes else "campos não identificados"
        tail = " Mídia já enviada preservada; nenhum vínculo alterado." if during_upload else " Nada enviado."
        super().__init__(f"{head} em: {text}.{tail} Gere nova prévia deste produto.")
