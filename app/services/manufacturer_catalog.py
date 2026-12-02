"""Produtos coletados de catálogos de fabricantes (Radar) → Catálogos e Comparador, com prévia e confirmação.

Coleta e publicação são separadas: o Radar guarda o que foi observado (radar_products/radar_evidence); o catálogo
(offers) só recebe produtos quando um gestor revisa a prévia e confirma. A publicação reaproveita INTEGRALMENTE a
importação de catálogos existente (Importações): mesmo leitor de tabela, mesmas regras de SKU (obrigatório, único,
até 255 caracteres), mesmo `publish_catalog` em modo "somente adicionar" (nada existente é sobrescrito), mesmo
registro de importação (CatalogImport/ImportRow, removível pela tela de Importações).

Regra de código: o SKU é o código publicado pelo fabricante (part number). Produto sem código publicado (famílias,
versões, acessórios) recebe o SKU "MODELO:<nome do modelo>", a mesma identidade que o Comparador usa
("modelo:<NOME>"), para Catálogos e Comparador mostrarem o mesmo conjunto (decisão do gestor em 02/12/2026). O campo
"Código do fabricante" fica vazio nesses itens: o SKU derivado nunca se passa por part number.

Depois de adicionadas, as ofertas entram na base publicada pelo fluxo normal "Publicar base" (snapshot) de Catálogos.
Para o Comparador de catálogos, o mesmo conjunto é exportado no formato "prm-catalogo-fabricante-1", lido pelo
adaptador próprio do comparador (o comparador lê arquivos com SHA-256, como as demais fontes).
"""
import csv
import hashlib
import io
import json
import tempfile
import uuid
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func, or_, select

from app.models import CatalogImport, Company, Offer
from app.models.product_radar import RadarEvidence, RadarProduct, RadarSource
from app.services.catalog_comparison.report import safe_cell
from app.services.catalog_comparison.text import clean_text

FORMAT = "prm-catalogo-fabricante-1"
COMPANY_PREFIX = "fabricante-"
MAX_ATTRIBUTES = 120
MODEL_SKU_PREFIX = "MODELO:"


def model_sku(model, name):
    """SKU de produto sem código publicado: nome do modelo (ou do produto) normalizado, como a identidade do Comparador."""
    label = clean_text(model) or clean_text(name)
    return (MODEL_SKU_PREFIX + label.upper())[:255] if label else ""
COMPARATOR_HEADERS = ["formato", "fabricante_codigo", "fabricante", "codigo", "modelo", "nome", "marca", "categoria", "tipo_registro",
                      "descricao", "url", "coletado_em", "especificacoes"]


def manufacturer_source(db, organization_id, code):
    source = db.scalar(select(RadarSource).where(RadarSource.organization_id == organization_id,
                                                 RadarSource.config["catalog_adapter"].as_string() == code))
    if source is None:
        raise HTTPException(404, "Fabricante sem fonte cadastrada no Radar.")
    return source


def collected(db, organization_id, source):
    """Produtos do fabricante no Radar (somente leitura), com a evidência mais recente daquela fonte."""
    rows = db.execute(select(RadarProduct, RadarEvidence).join(RadarEvidence, RadarEvidence.product_id == RadarProduct.id)
                      .where(RadarProduct.organization_id == organization_id, RadarEvidence.organization_id == organization_id,
                             RadarEvidence.source_id == source.id).order_by(RadarEvidence.last_seen_at.desc())).all()
    latest = {}
    for product, evidence in rows:
        latest.setdefault(product.id, (product, evidence))
    records = []
    for product, evidence in latest.values():
        payload = evidence.payload or {}
        catalog = payload.get("catalog") or {}
        code = (product.part_number or "").strip()
        records.append({"product_id": str(product.id), "code": code, "sku": code or model_sku(product.model, product.title),
                        "model": product.model or "",
                        "name": product.title or "", "brand": product.brand or product.manufacturer or source.name,
                        "manufacturer": product.manufacturer or product.brand or "", "category": product.category or "",
                        "record_type": catalog.get("record_type", ""), "description": product.description or "",
                        "url": evidence.url or product.source_url or "", "collected_at": evidence.last_seen_at.isoformat() if evidence.last_seen_at else "",
                        "specifications": {str(k): str(v) for k, v in (product.specifications or {}).items() if str(v).strip()},
                        "image_url": product.image_url or ""})
    records.sort(key=lambda r: (r["code"] == "", r["code"].casefold(), r["name"].casefold(), r["product_id"]))
    return records


def table_bytes(records):
    """Planilha da importação de catálogos (determinística: o mesmo conjunto gera o mesmo SHA-256 → idempotente)."""
    width = min(MAX_ATTRIBUTES, max((len(r["specifications"]) for r in records), default=0))
    headers = ["SKU", "Nome", "Marca", "Categoria", "Segmento", "Descricao", "Codigo fabricante", "Referencia", "URL",
               "Fornecedor", "Coletado em", "Tipo de registro"]
    for n in range(1, width + 1):
        headers += [f"Nome do atributo {n}", f"Valores do atributo {n}"]
    stream = io.StringIO()
    # Tudo entre aspas: o detector de separador da importação reconhece ";" mesmo com vírgulas nas descrições.
    writer = csv.writer(stream, delimiter=";", lineterminator="\r\n", quoting=csv.QUOTE_ALL)
    writer.writerow(headers)
    for r in records:
        row = [r["sku"], r["name"], r["brand"], r["category"], r["record_type"], r["description"], r["code"], r["model"], r["url"],
               r["manufacturer"], r["collected_at"], r["record_type"]]
        for k, v in list(r["specifications"].items())[:width]:
            row += [k, v]
        row += [""] * (len(headers) - len(row))
        writer.writerow(row)
    return ("﻿" + stream.getvalue()).encode("utf-8")


MAPPING = {"external_code": "SKU", "name": "Nome", "brand": "Marca", "category": "Categoria", "subcategory": "Segmento",
           "description": "Descricao", "manufacturer_code": "Codigo fabricante", "reference": "Referencia", "source_url": "URL",
           "supplier": "Fornecedor"}


def company_for(db, organization_id, source, create=False):
    code = COMPANY_PREFIX + (source.config or {}).get("catalog_adapter", "")
    company = db.scalar(select(Company).where(Company.organization_id == organization_id, Company.code == code))
    if company is None and create:
        if db.scalar(select(Company.id).where(Company.organization_id == organization_id, func.lower(Company.name) == source.name.lower())):
            raise HTTPException(409, f"Já existe uma origem de catálogo chamada “{source.name}”. Renomeie antes de publicar.")
        from urllib.parse import urlsplit
        company = Company(id=uuid.uuid4(), organization_id=organization_id, code=code, name=source.name,
                          domain=urlsplit(source.base_url).hostname, company_type="concorrente", active=True)
        db.add(company); db.flush()
    return company


def _parse(db, organization_id, source, records, company_code):
    from app.services.catalog_table import mapped_preview, read_table
    from app.config import get_settings
    data = table_bytes(records)
    with tempfile.TemporaryDirectory(prefix="prm-fabricante-") as temp:
        path = Path(temp) / f"catalogo-{(source.config or {}).get('catalog_adapter', 'fabricante')}.csv"
        path.write_bytes(data)
        table = read_table(path, max_rows=get_settings().max_import_rows)
        preview = mapped_preview(path, company_code, table, MAPPING, 1)
    return preview, hashlib.sha256(data).hexdigest()


def preview(db, user, code):
    """Prévia sem gravar: disponíveis, válidos, duplicados, a adicionar, rejeitados e dados ausentes."""
    source = manufacturer_source(db, user.organization_id, code)
    records = collected(db, user.organization_id, source)
    company = company_for(db, user.organization_id, source)
    company_code = company.code if company else COMPANY_PREFIX + code
    parsed, digest = _parse(db, user.organization_id, source, records, company_code)
    existing = {}
    if company:
        existing = dict(db.execute(select(Offer.external_code, Offer.id).where(Offer.company_id == company.id,
                                                                               Offer.organization_id == user.organization_id)).all())
    valid = [r for r in parsed.rows if not r.errors]
    rejected = [r for r in parsed.rows if r.errors]
    already = [r for r in valid if r.external_code in existing]
    to_add = [r for r in valid if r.external_code not in existing]
    codes = [r.external_code for r in to_add]
    elsewhere = {}
    if codes:
        for external, manufacturer, company_name in db.execute(
                select(Offer.external_code, Offer.manufacturer_code, Company.name).join(Company, Company.id == Offer.company_id)
                .where(Offer.organization_id == user.organization_id, Offer.active.is_(True),
                       Company.id != (company.id if company else uuid.uuid4()),
                       or_(Offer.external_code.in_(codes), Offer.manufacturer_code.in_(codes)))):
            for value in (external, manufacturer):
                if value in codes: elsewhere.setdefault(value, set()).add(company_name)
    by_code = {r["sku"]: r for r in records if r["sku"]}
    missing = {"sem_codigo": sum(not r["code"] for r in records), "sem_descricao": sum(not r["description"] for r in records),
               "sem_categoria": sum(not r["category"] for r in records), "sem_especificacoes": sum(not r["specifications"] for r in records),
               "sem_foto": sum(not r["image_url"] for r in records), "sem_url": sum(not r["url"] for r in records)}
    reasons = {}
    for row in rejected:
        for error in (["Sem código nem nome de modelo publicado pelo fabricante"] if not row.external_code else row.errors):
            reasons[error] = reasons.get(error, 0) + 1
    rejected_records = [r for r in records if not r["sku"]]
    by_type = {}
    for r in rejected_records:
        by_type[r["record_type"] or "sem tipo"] = by_type.get(r["record_type"] or "sem tipo", 0) + 1
    token = hashlib.sha256(json.dumps([str(source.id), digest, sorted(existing)], sort_keys=True).encode()).hexdigest()
    sample = lambda rows: [{"sku": r.external_code, "name": r.name, "category": r.category, "attributes":
                            len((by_code.get(r.external_code) or {}).get("specifications", {})),
                            "elsewhere": sorted(elsewhere.get(r.external_code, ()))} for r in rows[:30]]
    return {"source": {"id": str(source.id), "name": source.name, "code": code}, "format": FORMAT,
            "company": {"id": str(company.id), "name": company.name, "exists": True} if company else
                       {"id": None, "name": source.name, "exists": False, "group": "Concorrência (catálogo externo)"},
            "counts": {"available": len(records), "valid": len(valid), "duplicates_in_catalog": len(already),
                       "duplicates_other_catalogs": len([c for c in codes if c in elsewhere]), "to_add": len(to_add),
                       "rejected": len(rejected)},
            "missing": missing, "rejection_reasons": reasons, "rejected_by_type": by_type,
            "rejected_sample": [{"name": r["name"], "model": r["model"], "record_type": r["record_type"], "url": r["url"]} for r in rejected_records[:30]],
            "to_add_sample": sample(to_add), "already_sample": sample(already),
            "elsewhere_sample": [{"sku": c, "catalogs": sorted(v)} for c, v in list(elsewhere.items())[:30]],
            "file_sha256": digest, "preview_token": token, "mode": "add_only",
            "next_step": "Depois de adicionar, publique a base em Catálogos (Publicar base) para os produtos aparecerem na base publicada."}


def publish(db, user, code, token):
    """Confirmação: adiciona SOMENTE os produtos novos (modo add_only). O chamador faz o commit."""
    from app.services.catalog_import import publish_catalog
    from app.services.catalog_publication import lock_catalog
    lock_catalog(db, user.organization_id)
    current = preview(db, user, code)
    if token != current["preview_token"]:
        raise HTTPException(409, "Os dados mudaram desde a prévia. Gere uma nova prévia antes de publicar.")
    if not current["counts"]["to_add"]:
        raise HTTPException(409, "Nenhum produto novo para adicionar ao catálogo.")
    source = manufacturer_source(db, user.organization_id, code)
    company = company_for(db, user.organization_id, source, create=True)
    records = collected(db, user.organization_id, source)
    parsed, digest = _parse(db, user.organization_id, source, records, company.code)
    parsed.path = Path(f"radar-{code}-{digest[:12]}.csv")
    result = publish_catalog(db, parsed, company, created_by_id=user.id, mode="add_only")
    db.flush()
    batch = db.get(CatalogImport, result.import_id)
    if not result.idempotent:
        batch.source_path = f"radar://{source.id}"
        batch.mapping = {**MAPPING, "_mode": "add_only", "_origin": {"source_group": "competitor", "name": company.name, "id": str(company.id)},
                         "_radar": {"source_id": str(source.id), "adapter": code, "format": FORMAT, "products": current["counts"]["available"]}}
    return {"import_id": str(result.import_id), "idempotent": result.idempotent, "inserted": result.inserted,
            "unchanged": result.unchanged, "rejected": result.rejected, "company": {"id": str(company.id), "name": company.name, "code": company.code},
            "catalog_url": "/catalogos?view=legacy&company=" + company.code, "next_step": current["next_step"]}


def comparator_file(db, user, code):
    """Arquivo de entrada do Comparador de catálogos (formato próprio, lido pelo ManufacturerCatalogAdapter)."""
    source = manufacturer_source(db, user.organization_id, code)
    stream = io.StringIO()
    writer = csv.writer(stream, delimiter=";", lineterminator="\r\n")
    writer.writerow(COMPARATOR_HEADERS)
    for r in collected(db, user.organization_id, source):
        # Valores raspados de sites externos: neutraliza fórmulas (o ManufacturerCatalogAdapter remove o apóstrofo ao ler).
        writer.writerow([safe_cell(v) for v in (
            FORMAT, code, source.name, r["code"], r["model"], r["name"], r["brand"], r["category"], r["record_type"],
            r["description"], r["url"], r["collected_at"], json.dumps(r["specifications"], ensure_ascii=False, sort_keys=True))])
    return "﻿" + stream.getvalue(), f"Catalogo_Fabricante_{code}.csv"
