"""Cadastro de PRODUTO NOVO na loja a partir da pasta do SKU (opção "Produto novo" do Cadastro via API).

A pasta do SKU traz, além das fotos e documentos de sempre:

    produto.txt     Título, Categoria, Descrição curta, Marca, Preço e "Atributo <nome>: <valor>"
    descricao.html  descrição completa (HTML como foi escrito, animações com <script>/<style> inclusive)

A prévia só LÊ a loja: confere que o SKU não existe, resolve categorias e atributos globais e monta exatamente o que
será criado. O envio (depois de aprovação e confirmação, com as mesmas travas do envio de arquivos) sobe as fotos e
os documentos e cria o produto PUBLICADO numa única chamada, conferida por releitura. Se o SKU já existir, nada é
criado aqui: vale o fluxo normal de atualização de arquivos. Desfazer = mover o produto criado para a lixeira.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import time
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from app.services import store_publish_grant as grants
from app.services import store_write_gate
from app.services.registration_core import fold
from app.services.store_document_update import KEY as WCDA_KEY, known_media_document
from app.services.store_publish import MIMES, StagingPublisher, file_info, store_refusal
from app.services.store_registration_plan import (classify_by_index, file_plan, folder_inventory, format_filesize,
                                                  image_position, prepare_files)

SHEET_NAMES = ("produto.txt",)
DESCRIPTION_NAMES = ("descricao.html", "descrição.html", "descricao.htm", "descrição.htm")
MAX_SHEET_BYTES = 256 * 1024
MAX_DESCRIPTION_BYTES = 2 * 1024 * 1024
MAX_ATTRIBUTES = 15
SCOPE = "create_product"
STATUS = "publish"
CREATE_CAPABILITIES = ("upload_files", "edit_products", "publish_products", "edit_published_products")
TRASH_CAPABILITIES = ("delete_products", "delete_published_products")

# Chaves aceitas no produto.txt (comparadas sem acento/maiúsculas).
FIELDS = {
    "titulo": "name", "nome": "name", "nome do produto": "name", "title": "name",
    "categoria": "categories", "categorias": "categories", "category": "categories",
    "descricao curta": "short", "resumo": "short", "short description": "short",
    "descricao": "description", "description": "description",
    "marca": "brand", "fabricante": "brand", "brand": "brand",
    "preco": "price", "preco regular": "price", "price": "price",
    "preco promocional": "sale_price",
    "ean": "ean", "gtin": "ean", "gtin/ean": "ean",
    "tags": "tags", "tag": "tags",
    "ocultar preco": "hide_price", "esconder preco": "hide_price",
    "seo titulo": "seo_title", "titulo seo": "seo_title",
    "seo descricao": "seo_description", "descricao seo": "seo_description",
}


# --- produto.txt -----------------------------------------------------------------------------------

def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _pick(folder: Path, names, suffixes):
    """O arquivo com o nome padrão; sem ele, o ÚNICO arquivo com a extensão na raiz da pasta do SKU."""
    files = [p for p in folder.iterdir() if p.is_file() and not p.is_symlink()]
    for name in names:
        found = [p for p in files if p.name.casefold() == name.casefold()]
        if found:
            return found[0]
    candidates = [p for p in files if p.suffix.lower() in suffixes]
    return candidates[0] if len(candidates) == 1 else None


def parse_price(value: str) -> str:
    """'R$ 1.234,56' -> '1234.56'; '159,9' -> '159.90'. Vazio = sem preço."""
    text = re.sub(r"(?i)r\$|\s", "", value or "")
    if not text:
        return ""
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", text):
        raise ValueError(f"Preço inválido: {value!r}. Use, por exemplo, 159,90.")
    return f"{float(text):.2f}"


def parse_sheet(text: str):
    """Linhas "Chave: valor"; linha sem chave continua o valor anterior (descrição curta em várias linhas).
    Devolve (campos, avisos)."""
    fields = {"categories": [], "attributes": [], "tags": []}
    warnings, last = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            if last: fields[last] += "\n"      # linha em branco separa parágrafos da descrição curta
            continue
        if line.startswith("#"):
            continue
        match = re.match(r"^([^:]{1,80}):\s*(.*)$", line)
        key = fold(match[1]) if match else ""
        attribute = re.match(r"^atributo\s+(.+)$", key) if match else None
        if match and (key in FIELDS or attribute):
            value = match[2].strip()
            if attribute:
                name = re.sub(r"(?i)^atributo\s+", "", match[1].strip())
                values = [v.strip() for v in value.split("|") if v.strip()]
                if values:
                    fields["attributes"].append({"name": name[:200], "values": values})
                last = None
                continue
            target = FIELDS[key]
            if target == "categories":
                fields["categories"] += [c.strip() for c in re.split(r"[;\n]", value) if c.strip()]
                last = None
            elif target == "tags":
                seen_tags = {fold(t) for t in fields["tags"]}
                for tag in (t.strip() for t in re.split(r"[|;,\n]", value) if t.strip()):
                    key_tag = fold(tag)
                    if key_tag not in seen_tags:
                        seen_tags.add(key_tag)
                        fields["tags"].append(tag)
                last = None
            elif target in fields and target not in {"short", "description"}:
                warnings.append(f"produto.txt linha {number}: '{match[1].strip()}' repetido; vale o primeiro.")
            else:
                fields[target] = fields[target] + "\n" + value if target in fields else value
                last = target if target in {"short", "description"} else None
            continue
        if last:
            fields[last] += "\n" + line
            continue
        warnings.append(f"produto.txt linha {number} ignorada (chave desconhecida): {line[:80]}")
    return fields, warnings


# --- descricao.html: vai para a loja como foi escrita (animações com <script>/<style> inclusive) -------

# Tags que mudam a PÁGINA INTEIRA da loja (endereço base dos links, redirecionamento, molduras): recusadas.
PAGE_TAGS = {"base", "meta", "frameset", "frame"}
CODE_TAGS = ("script", "style")
CODE_BLOCK = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
HEAD_KEEP = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>|<link\b[^>]*>", re.I | re.S)


class _Scanner(HTMLParser):
    """Só observa (não reescreve): tags que afetam a página toda e de onde a descrição carrega arquivos externos."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blockers, self.hosts = [], set()

    def handle_starttag(self, tag, attrs):
        if tag in PAGE_TAGS:
            self.blockers.append(f"<{tag}> altera a página inteira da loja e não é aceito na descrição.")
            return
        for name, value in attrs:
            if name in {"src", "href"} and tag in {"script", "link", "iframe"} and value:
                host = urlsplit(html.unescape(value).strip()).hostname
                if host:
                    self.hosts.add(host.lower())

    handle_startendtag = handle_starttag


def code_counts(fragment: str) -> dict:
    """Quantos blocos <script>/<style> completos a descrição tem (conferido de novo na releitura da loja)."""
    found = [m[1].lower() for m in CODE_BLOCK.finditer(fragment or "")]
    return {tag: found.count(tag) for tag in CODE_TAGS}


def sanitize_description(raw: str):
    """(html, bloqueios, avisos). A descrição é enviada exatamente como escrita, com animações (<script>/<style>).
    De um documento completo usa o <body> mais os <style>/<script>/<link> do <head>."""
    body = re.search(r"<body\b[^>]*>(.*)</body\s*>", raw, re.I | re.S)
    content = raw
    if body:
        head = re.search(r"<head\b[^>]*>(.*?)</head\s*>", raw, re.I | re.S)
        kept = [m[0] for m in HEAD_KEEP.finditer(head[1] if head else "")]
        content = "\n".join(kept + [body[1]])
    content = content.strip()
    blockers, warnings = [], []
    if "\x00" in content:
        blockers.append("descricao.html com caractere nulo; salve o arquivo de novo como texto (UTF-8).")
    scanner = _Scanner()
    scanner.feed(content.replace("\x00", ""))
    scanner.close()
    blockers += list(dict.fromkeys(scanner.blockers))[:10]
    counts = code_counts(content)
    if any(counts.values()):
        warnings.append(f"Descrição com animação/código ({counts['script']} <script>, {counts['style']} <style>): vai "
                        "para a loja exatamente como está. O produto é criado como rascunho, conferido e só então "
                        "publicado; se a loja remover o código, ele fica em rascunho.")
    if scanner.hosts:
        warnings.append("A descrição carrega arquivos de: " + ", ".join(sorted(scanner.hosts))[:300] + ".")
    return content, blockers, warnings


def _text_html(text: str) -> str:
    """Texto simples do produto.txt -> parágrafos HTML escapados."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return "".join("<p>" + "<br>".join(html.escape(l.strip(), quote=False) for l in p.splitlines()) + "</p>"
                   for p in paragraphs)


def plain_text(fragment: str, limit=600) -> str:
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", CODE_BLOCK.sub(" ", fragment or ""))).split())
    return text[:limit] + ("…" if len(text) > limit else "")


def read_product(folder: Path):
    """Campos do produto novo lidos da pasta: (dados, bloqueios, avisos)."""
    blockers, warnings = [], []
    sheet = _pick(folder, SHEET_NAMES, {".txt"})
    if not sheet:
        return None, ["Produto novo sem produto.txt na pasta do SKU (título, categoria, descrição curta...)."], []
    if sheet.stat().st_size > MAX_SHEET_BYTES:
        return None, ["produto.txt acima de 256 KB."], []
    fields, sheet_warnings = parse_sheet(_decode(sheet.read_bytes()))
    warnings += sheet_warnings
    name = " ".join((fields.get("name") or "").split())
    if not name:
        blockers.append("produto.txt sem Título.")
    elif len(name) > 200:
        blockers.append("Título acima de 200 caracteres.")
    if not fields["categories"]:
        blockers.append("produto.txt sem Categoria (ex.: Categoria: Fontes > Fontes Chaveadas).")
    description = ""
    page = _pick(folder, DESCRIPTION_NAMES, {".html", ".htm"})
    if page:
        if page.stat().st_size > MAX_DESCRIPTION_BYTES:
            blockers.append("descricao.html acima de 2 MB.")
        else:
            description, problems, notes = sanitize_description(_decode(page.read_bytes()))
            blockers += problems
            warnings += notes
    elif fields.get("description"):
        description = _text_html(fields["description"])
    else:
        warnings.append("Sem descricao.html: o produto será criado sem descrição completa.")
    if page and fields.get("description"):
        warnings.append("Descrição no produto.txt ignorada: vale o descricao.html.")
    short = _text_html(fields.get("short", ""))
    if len(short) > 5000:
        blockers.append("Descrição curta acima de 5000 caracteres.")
    prices = {}
    for key in ("price", "sale_price"):
        try:
            prices[key] = parse_price(fields.get(key, ""))
        except ValueError as exc:
            blockers.append(str(exc))
            prices[key] = ""
    if prices["sale_price"] and (not prices["price"] or float(prices["sale_price"]) >= float(prices["price"])):
        blockers.append("Preço promocional exige Preço e precisa ser menor que ele.")
    attributes, seen = [], set()
    brand = " ".join((fields.get("brand") or "").split())
    for item in ([{"name": "Marca", "values": [brand]}] if brand else []) + fields["attributes"]:
        key = fold(item["name"])
        if key in seen:
            if key == "marca" and brand:
                warnings.append("Marca informada duas vezes (Marca e Atributo Marca); vale a primeira.")
                continue
            blockers.append(f"Atributo repetido: {item['name']}.")
            continue
        seen.add(key)
        attributes.append(item)
    if len(attributes) > MAX_ATTRIBUTES:
        blockers.append(f"Mais de {MAX_ATTRIBUTES} atributos.")
    # Título, marca e atributos são texto puro na loja (temas os exibem sem escapar): HTML aqui é recusado.
    ean = " ".join((fields.get("ean") or "").split())
    if len(ean) > 64:
        blockers.append("EAN/GTIN acima de 64 caracteres.")
    tags = []
    seen_tags = set()
    for tag in fields.get("tags") or []:
        clean_tag = " ".join(tag.split())
        if not clean_tag:
            continue
        if len(clean_tag) > 120:
            blockers.append(f"Tag acima de 120 caracteres: {clean_tag[:40]}.")
            continue
        ktag = fold(clean_tag)
        if ktag not in seen_tags:
            seen_tags.add(ktag)
            tags.append(clean_tag)
    hide_price = fold(fields.get("hide_price") or "") in {"yes", "sim", "true", "1"}
    seo_title = " ".join((fields.get("seo_title") or "").split())
    if len(seo_title) > 200:
        blockers.append("SEO título acima de 200 caracteres.")
    seo_description = " ".join((fields.get("seo_description") or "").split())
    if len(seo_description) > 500:
        blockers.append("SEO descrição acima de 500 caracteres.")
    texts = [name, brand, ean] + tags + [a["name"] for a in attributes] + [v for a in attributes for v in a["values"]]
    if any(re.search(r"[<>]", t or "") for t in texts):
        blockers.append("Título, marca, EAN, tags e atributos não podem conter < ou > (HTML só no descricao.html).")
    data = {"name": name, "categories": fields["categories"], "short_description": short, "description": description,
            "brand": brand, "attributes": attributes, "regular_price": prices["price"], "sale_price": prices["sale_price"],
            "ean": ean, "tags": tags, "hide_price": hide_price, "seo_title": seo_title, "seo_description": seo_description,
            "sources": [sheet.name] + ([page.name] if page else [])}
    return data, blockers, warnings


# --- Prévia (somente leitura) ----------------------------------------------------------------------

def _resolve_attributes(woo, attributes):
    globals_by_name = {}
    for attribute in woo.attributes() if attributes else []:
        globals_by_name.setdefault(fold(attribute["name"]), []).append(attribute)
    result = []
    for position, attribute in enumerate(attributes):
        matches = globals_by_name.get(fold(attribute["name"]), [])
        if len(matches) > 1:
            raise ValueError(f"Atributo global ambíguo na loja: {attribute['name']}.")
        data = {"name": attribute["name"], "position": position, "visible": True, "variation": False,
                "options": attribute["values"]}
        if matches:
            data["id"] = int(matches[0]["id"])
            data["name"] = matches[0]["name"]
        result.append(data)
    return result


def _images(folder: Path, sku: str, company: str, max_mib: int):
    """Fotos do produto novo: com manifesto PRM, a ordem dele; sem manifesto, <SKU>_1 é a principal e _2.. a galeria."""
    files = prepare_files(folder, sku, company=company, numbered=True)
    candidates = [p for p in ([files["main_image"]] if files["main_image"] else []) + files["gallery"]
                  if Path(p).suffix.lower() in MIMES]
    infos = [{"path": str(p), **file_info(p, max_mib)} for p in candidates]
    blockers, ignored = [], [{"name": i["name"], "label": "Formato não enviado",
                              "reason": "SVG/GIF não é enviado; use PNG/JPG/WEBP (Resolução de Imagens)."}
                             for i in files.get("unsupported_images", [])]
    if files["manifest"]:
        ordered = infos
    else:
        rule = classify_by_index(infos, sku)
        if rule["duplicates"]:
            blockers.append("Mais de uma foto na mesma posição: " + ", ".join(f"_{n}" for n in rule["duplicates"]) + ".")
        ordered = ([rule["main"]] if rule["main"] else []) + rule["gallery"]
        ignored += [{"name": c["name"], "label": "Fora do padrão",
                     "reason": f"Foto fora do padrão {sku}_<n>.ext; não entra no produto."} for c in rule["outside"]]
        if not rule["main"] and infos:
            blockers.append(f"Sem foto principal: nomeie a principal como {sku}_1 (.jpg/.png/.webp).")
    if not ordered and not blockers:
        blockers.append(f"Produto novo sem fotos: inclua ao menos {sku}_1.jpg (principal).")
    images = [{**item, "role": "main_image" if n == 0 else "gallery"} for n, item in enumerate(ordered)]
    unsupported = [d for d in files["downloads"] if Path(d["path"]).suffix.lower() not in MIMES]
    documents = [{**d, **file_info(d["path"], max_mib)} for d in files["downloads"] if d not in unsupported]
    ignored += [{"name": Path(d["path"]).name, "label": d["label"], "reason": "Formato não suportado para upload."}
                for d in unsupported]
    ignored += [{"name": d["name"], "label": "Datasheet do fornecedor",
                 "reason": "Datasheet original do fornecedor não é publicado; somente o datasheet gerado pelo PRM."}
                for d in files.get("excluded", [])]
    return images, documents, blockers, ignored, files


def creation_plan(woo, folder: Path, sku: str, company: str, max_mib: int):
    """Plano + Dry Run da criação (sem nenhuma escrita). O chamador sela a autorização."""
    product, blockers, warnings = read_product(folder)
    images, documents, image_blockers, ignored, files = _images(folder, sku, company, max_mib)
    blockers += image_blockers
    warnings += files["warnings"]
    payload, category_names = None, []
    if product:
        payload = {"name": product["name"], "type": "simple", "status": STATUS, "sku": sku,
                   "description": product["description"], "short_description": product["short_description"]}
        if product["regular_price"]:
            payload["regular_price"] = product["regular_price"]
        if product["sale_price"]:
            payload["sale_price"] = product["sale_price"]
        if product.get("ean"):
            payload["global_unique_id"] = product["ean"]
        extra_meta = []
        if product.get("hide_price"):
            extra_meta.append({"key": "_hide_product_price", "value": "yes"})
        if product.get("seo_title"):
            extra_meta.append({"key": "_yoast_wpseo_title", "value": product["seo_title"]})
        if product.get("seo_description"):
            extra_meta.append({"key": "_yoast_wpseo_metadesc", "value": product["seo_description"]})
        if extra_meta:
            payload["meta_data"] = extra_meta
        try:
            ids = woo.resolve_category_ids(product["categories"], woo.categories()) if product["categories"] else []
            payload["categories"] = [{"id": i} for i in ids]
            category_names = product["categories"]
        except ValueError as exc:
            blockers.append(str(exc) + " Crie a categoria na loja ou corrija o nome no produto.txt.")
        try:
            payload["attributes"] = _resolve_attributes(woo, product["attributes"])
        except ValueError as exc:
            blockers.append(str(exc))
    # Mesma contabilidade de arquivos do envio normal, contra um produto vazio (nada vinculado ainda).
    dry = file_plan({"images": [], "meta_data": []}, images, documents)
    dry["blockers"] = [b for b in dry["blockers"] if not b.startswith("Nada a enviar")] + blockers
    dry.update({
        "dry_run": True, "writes_allowed": False, "scope": SCOPE, "action": "create", "product_id": None, "sku": sku,
        "writable_keys": sorted({*(payload or {}), "images", "meta_data"}),
        "payload": payload,
        "product": {"name": (product or {}).get("name", ""), "status": STATUS, "categories": category_names,
                    "brand": (product or {}).get("brand", ""), "regular_price": (product or {}).get("regular_price", ""),
                    "sale_price": (product or {}).get("sale_price", ""),
                    "ean": (product or {}).get("ean", ""),
                    "tags": list((product or {}).get("tags") or []),
                    "hide_price": bool((product or {}).get("hide_price")),
                    "seo_title": (product or {}).get("seo_title", ""),
                    "seo_description": (product or {}).get("seo_description", ""),
                    "attributes": [{"name": a["name"], "values": a["values"]} for a in (product or {}).get("attributes", [])],
                    "short_description_text": plain_text((product or {}).get("short_description", ""), 1000),
                    "description_text": plain_text((product or {}).get("description", ""), 600),
                    "description_chars": len((product or {}).get("description", "")),
                    "sources": (product or {}).get("sources", [])},
        **({"tag_names": list(product["tags"])} if product and product.get("tags") else {}),
        "ignored": ignored,
        "files_inventory_sha256": folder_inventory(folder),
        "rollback": {"strategy": "Mover o produto criado para a lixeira da loja (recuperável por lá), só se ele não "
                                 "tiver sido alterado depois da criação.", "media_deletion": False},
        "dependencies": ["O produto é criado PUBLICADO, já com fotos e documentos, numa única chamada conferida por releitura."],
    })
    plan = {"create": True, "product_id": None, "snapshot_hash": None, "protected_hash": None,
            "images": images, "downloads": documents, "sources": files.get("sources", []), "out_of_scope": [],
            "existing_images": 0, "existing_documents": 0, "dry_run": dry, "warnings": warnings}
    return plan


# --- Envio e desfazer -------------------------------------------------------------------------------

def journal_key(dry):
    # Antes de existir, o produto não tem ID: a chave é a do Dry Run (mesma usada por has_recovery/request_rollback).
    return grants.update_key(None, dry["dry_run_sha256"])


def created_state(product):
    """O que o PRM criou e confere antes de desfazer: campos comerciais, fotos, documentos e status."""
    wcda = [m.get("value") for m in product.get("meta_data", []) if m.get("key") == WCDA_KEY]
    state = {"sku": product.get("sku"), "name": product.get("name"), "status": product.get("status"),
             "description": product.get("description"), "short_description": product.get("short_description"),
             "regular_price": product.get("regular_price"), "sale_price": product.get("sale_price"),
             "categories": sorted(c.get("id") for c in product.get("categories", [])),
             "images": [i.get("id") for i in product.get("images", [])], "wcda": wcda}
    return hashlib.sha256(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class ProductCreator(StagingPublisher):
    """Mesmas credenciais, autorização por item, journal e uploads do envio de arquivos; só a gravação final muda."""

    def verify_create_permissions(self, capabilities, method, path):
        from app.services.store_http import read_json
        me = read_json(self.wp, "users/me", {"context": "edit", "_fields": "id,capabilities"})
        caps = me.get("capabilities") if isinstance(me, dict) else None
        if not isinstance(caps, dict):
            raise ValueError("Capacidades do usuário WordPress indisponíveis.")
        missing = [c for c in capabilities if caps.get(c) is not True]
        allow = lambda r: {m.strip().upper() for m in r.headers.get("allow", "").split(",") if m.strip()} if r.status_code == 200 else set()
        if method not in allow(self.options(self.woo.client, path)):
            missing.append(f"{method} {path}")
        if method == "POST" and "POST" not in allow(self.options(self.wp, "media")):
            missing.append("POST media")
        if missing:
            raise ValueError("Permissões insuficientes para cadastrar produto: " + ", ".join(missing) + ". Nada enviado.")
        return {"user_id": me.get("id"), "capabilities": list(capabilities)}

    def _resolve_or_create_tags(self, names: list[str]) -> list[dict]:
        resolved = []
        seen_ids = set()
        for raw_name in names:
            name = " ".join((raw_name or "").split())
            if not name:
                continue
            existing = self.woo.find_tag(name)
            if existing and type(existing.get("id")) is int and existing["id"] > 0:
                tag_id = int(existing["id"])
            else:
                store_write_gate.require("publish")
                resp = self.woo.client.post("products/tags", json={"name": name})
                tag_id = None
                if resp.status_code == 201:
                    body = resp.json()
                    if isinstance(body, dict) and type(body.get("id")) is int and body["id"] > 0:
                        tag_id = int(body["id"])
                elif resp.status_code == 400:
                    try:
                        body = resp.json()
                    except ValueError:
                        body = {}
                    if isinstance(body, dict) and body.get("code") == "term_exists":
                        res_id = (body.get("data") or {}).get("resource_id")
                        if type(res_id) is int and res_id > 0:
                            tag_id = int(res_id)
                if tag_id is None:
                    found_again = self.woo.find_tag(name)
                    if found_again and type(found_again.get("id")) is int and found_again["id"] > 0:
                        tag_id = int(found_again["id"])
                if tag_id is None:
                    raise ValueError(f"Não foi possível criar/localizar a tag '{name}' (HTTP {resp.status_code}).")
            if tag_id not in seen_ids:
                seen_ids.add(tag_id)
                resolved.append({"id": tag_id})
        return resolved

    def _finish(self, key, product, expected, uploaded, audit):
        code = expected.get("code")          # descrição com <script>/<style>: criada como rascunho e conferida antes
        hide_ok = (not expected.get("hide_price")) or any(
            m.get("key") == "_hide_product_price" and m.get("value") == "yes"
            for m in (product.get("meta_data") or [])
        )
        if (product.get("sku") != self.sku or [i.get("id") for i in product.get("images", [])] != expected["images"]
                or product.get("status") not in ({STATUS, "draft"} if code else {STATUS})
                or [m.get("value") for m in product.get("meta_data", []) if m.get("key") == WCDA_KEY] != expected["wcda"]
                or not hide_ok):
            raise ValueError("Produto criado, mas a releitura não confere com o Dry Run; reconciliar na loja antes de repetir.")
        rollback = {"product_id": product["id"], "strategy": "trash", "media_uploaded": [m["id"] for m in uploaded.values()],
                    "media_deletion": False}
        if code and product.get("status") == "draft":
            if code_counts(product.get("description")) != code:
                # A loja (filtro do WordPress) tirou o código: o produto fica em rascunho, nunca publicado quebrado.
                self.journal.put(key, {"state": "done", "product_id": product["id"], "expected": expected,
                                       "created_state": created_state(product), "rollback": rollback})
                audit("code_stripped", {"product_id": product["id"], "sent": code,
                                        "stored": code_counts(product.get("description"))})
                raise ValueError(f"Produto {product['id']} criado como RASCUNHO: a loja removeu <script>/<style> da "
                                 "descrição (filtro do WordPress para a API). Não foi publicado. Revise a descrição "
                                 "pelo editor do WordPress antes de publicar, ou use Restaurar para mandá-lo à lixeira.")
            store_write_gate.require("publish")
            self.journal.put(key, {"state": "publishing", "product_id": product["id"], "expected": expected})
            audit("publish_sent", {"product_id": product["id"]})
            try:
                self.woo.client.put(f"products/{product['id']}", json={"status": STATUS})
            except httpx.RequestError:
                pass
            product = self.woo.product(product["id"])
            if product.get("status") != STATUS or code_counts(product.get("description")) != code:
                raise ValueError(f"Produto {product['id']} criado, mas a publicação não foi confirmada pela releitura; "
                                 "conferir na loja antes de repetir.")
        self.journal.put(key, {"state": "done", "product_id": product["id"], "expected": expected,
                               "created_state": created_state(product), "rollback": rollback})
        audit("verified", {"product_id": product["id"], "images": len(expected["images"])})
        return {"status": "done", "verified": True, "created": True, "product_id": product["id"],
                "permalink": product.get("permalink") or "", "images": expected["images"],
                "documents_added": len(expected["wcda"][0]) if expected["wcda"] else 0,
                "uploads": [{"media_id": m["id"], "reused": m["reused"]} for m in uploaded.values()], "rollback": rollback}

    def execute(self, plan, *, audit=lambda event, detail=None: None):
        if self.authorization_check: self.authorization_check()
        dry = plan["dry_run"]; approval = plan.get("approval") or {}
        if dry.get("scope") != SCOPE or not plan.get("create") or not dry.get("payload"):
            raise ValueError("Plano de criação inválido; refaça a prévia. Nada enviado.")
        if approval.get("dry_run_sha256") != dry["dry_run_sha256"]:
            raise ValueError("Dry Run não aprovado ou alterado após a aprovação.")
        if dry["blockers"]:
            raise ValueError("Dry Run com bloqueios; nada enviado.")
        key = journal_key(dry)
        entry = self.journal.get(key) or {}
        existing = self.woo.find_by_sku(self.sku)
        if existing:
            # Resposta perdida de um envio anterior DESTE Dry Run: aceito só se a loja mostra exatamente o esperado.
            if entry.get("state") in {"sending", "publishing", "done"} and entry.get("expected"):
                return self._finish(key, self.woo.product(existing["id"]), entry["expected"], {}, audit)
            raise ValueError("O SKU passou a existir na loja depois da prévia. Refaça a prévia: o PRM vai atualizar os "
                             "arquivos do produto existente em vez de criar outro. Nada enviado.")
        if entry.get("state") == "done":
            raise ValueError("Produto criado por este Dry Run não está mais na loja (removido?); refaça a prévia.")
        if len(plan["images"]) != len(dry["images"]["actions"]) or len(plan["downloads"]) != len(dry["documents"]["actions"]):
            raise ValueError("Plano de arquivos inconsistente com o Dry Run.")
        audit("permissions_verified", self.verify_create_permissions(CREATE_CAPABILITIES, "POST", "products"))
        images = [i for i, a in zip(plan["images"], dry["images"]["actions"]) if a["action"] == "upload" and a["sha256"] == i["sha256"]]
        documents = [d for d, a in zip(plan["downloads"], dry["documents"]["actions"]) if a["action"] == "add" and a["sha256"] == d["sha256"]]
        uploaded = {}
        for item in images + documents:
            media = self.upload(item["path"], item)
            uploaded[item["sha256"]] = media
            audit("upload_reused" if media["reused"] else "upload_done", {"name": item["name"], "media_id": media["id"]})
        payload = deepcopy(dry["payload"])
        order = list(dict.fromkeys(uploaded[i["sha256"]]["id"] for i in images))
        payload["images"] = [{"id": i} for i in order]
        wcda = [known_media_document(d["label"], Path(unquote(urlsplit(uploaded[d["sha256"]]["source_url"]).path)).name,
                                     format_filesize(d["bytes"]), uploaded[d["sha256"]]) for d in documents]
        meta_entries = list(payload.get("meta_data") or [])
        if wcda:
            meta_entries.append({"key": WCDA_KEY, "value": wcda})
        if meta_entries:
            payload["meta_data"] = meta_entries
        if dry.get("tag_names"):
            payload["tags"] = self._resolve_or_create_tags(dry["tag_names"])
        expected = {"images": order, "wcda": [wcda] if wcda else []}
        if any(m.get("key") == "_hide_product_price" and m.get("value") == "yes" for m in meta_entries):
            expected["hide_price"] = True
        code = code_counts(payload.get("description"))
        if any(code.values()):
            # Com <script>/<style>: nasce rascunho; só é publicado se a releitura mostrar o código intacto.
            payload["status"] = "draft"
            expected["code"] = code
        if self.authorization_check: self.authorization_check()
        if self.woo.find_by_sku(self.sku):
            raise ValueError("O SKU passou a existir na loja durante o envio; nada criado. Refaça a prévia.")
        store_write_gate.require("publish")
        self.journal.put(key, {"state": "sending", "at": time.time(), "expected": expected})
        audit("create_sent", {"keys": sorted(payload)})
        try:
            response = self.woo.client.post("products", json=payload)
        except httpx.RequestError:
            response = None
        created = None
        if response is not None and response.status_code == 201:
            try:
                body = response.json()
                created = body.get("id") if isinstance(body, dict) and type(body.get("id")) is int and body["id"] > 0 else None
            except ValueError:
                created = None
        if created is None:
            # Resposta perdida ou recusada: a loja é consultada; só existe produto se ela mostrar este SKU.
            found = self.woo.find_by_sku(self.sku)
            if not found:
                if response is not None and response.status_code != 201:
                    self.journal.put(key, {"state": "rejected", "status": response.status_code})
                    raise ValueError("A loja recusou a criação do produto: " + store_refusal(response, 0).split(": o limite")[0])
                raise ValueError("Criação não confirmada (sem resposta da loja); consulte a loja antes de repetir.")
            created = found["id"]
        return self._finish(key, self.woo.product(created), expected, uploaded, audit)

    def rollback(self, plan, *, audit=lambda event, detail=None: None):
        """Move o produto criado para a lixeira (DELETE sem force). Mídias ficam na biblioteca."""
        if self.authorization_check: self.authorization_check()
        key = journal_key(plan["dry_run"])
        entry = self.journal.get(key) or {}
        if entry.get("state") != "done" or not (entry.get("rollback") or {}).get("product_id"):
            raise ValueError("Não há produto criado registrado para desfazer.")
        rollback_key = "rollback:" + key
        if (self.journal.get(rollback_key) or {}).get("state") == "done":
            return {"status": "rolled_back", "reconciled": True}
        identifier = entry["rollback"]["product_id"]
        product = self.woo.product(identifier)
        if product.get("status") == "trash":
            self.journal.put(rollback_key, {"state": "done"})
            return {"status": "rolled_back", "verified": True, "trashed": True, "reconciled": True}
        if product.get("sku") != self.sku:
            raise ValueError("SKU do produto mudou; desfazer recusado.")
        if created_state(product) != entry["created_state"]:
            raise ValueError("O produto foi alterado na loja depois da criação; o PRM não o remove. "
                             "Se quiser desfazer, mova-o para a lixeira pelo WooCommerce.")
        audit("permissions_verified", self.verify_create_permissions(TRASH_CAPABILITIES, "DELETE", f"products/{identifier}"))
        if self.authorization_check: self.authorization_check()
        store_write_gate.require("publish")
        self.journal.put(rollback_key, {"state": "sending"})
        audit("rollback_trash_sent", {"product_id": identifier})
        try:
            status = self.woo.client.delete(f"products/{identifier}").status_code
        except httpx.RequestError:
            status = None
        verified = self.woo.product(identifier)
        if status not in {200, None} or verified.get("status") != "trash":
            raise ValueError("Envio para a lixeira não confirmado pela releitura; conferir na loja.")
        self.journal.put(rollback_key, {"state": "done"})
        audit("rolled_back", {"product_id": identifier, "trashed": True, "media_kept": entry["rollback"]["media_uploaded"]})
        return {"status": "rolled_back", "verified": True, "trashed": True, "product_id": identifier,
                "media_kept": entry["rollback"]["media_uploaded"], "media_deletion": False}
