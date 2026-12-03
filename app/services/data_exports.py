"""Central de Exportações: conjuntos de dados do PRM em CSV, Excel ou ZIP, gerados em segundo plano.

Segurança e permissões
- Cada conjunto tem lista FECHADA de campos (allowlist): senhas, hashes, tokens, sessões, chaves e segredos de integração
  nunca fazem parte de nenhum conjunto.
- O escopo de cada conjunto repete a regra da tela correspondente (vendedor: só os próprios fornecedores, tarefas e
  reuniões; catálogo público sem dados internos); a organização é sempre a do usuário (o PRM não tem perfil multi-org).
- "Exportar tudo" (todos os conjuntos de uma vez) exige gestor/desenvolvedor.
- Toda célula de texto é protegida contra CSV/Formula Injection; códigos e SKUs vão como TEXTO (zeros à esquerda,
  notação científica e datas automáticas do Excel não alteram o valor).
- Leitura em lotes (yield_per) e escrita em fluxo (CSV) ou write-only (XLSX): memória constante.
- O arquivo fica em disco fora da área estática, é baixado só por quem pediu (sessão autenticada), expira e é apagado.
"""
import csv
import hashlib
import io
import json
import logging
import os
import shutil
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import String, and_, cast, func, inspect, or_, select
from sqlalchemy.orm import Session

from app.models.commercial_data import DataExportJob
from app.models.identity import User
from app.services.access import MANAGERS

log = logging.getLogger("prm.exports")
ZONE = ZoneInfo("America/Sao_Paulo")
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="prm-export")
STALE_MINUTES = 30


def now():
    return datetime.now(timezone.utc)


def text(value):
    """Tudo vira texto estável: datas ISO no fuso de Brasília, decimais sem perda, listas/objetos em JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "sim" if value else "não"
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(ZONE).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value == value.to_integral() else format(value, "f")
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    return str(value)


def safe(value):
    value = text(value)
    # Espaços/tabulações à esquerda não escondem uma fórmula (" =1+1" também é interpretado por algumas planilhas).
    risky = value.startswith(FORMULA_START) or value.lstrip(" \t\r\n").startswith(FORMULA_START[:4])
    return "'" + value if risky else value


@dataclass
class Dataset:
    key: str
    label: str
    group: str
    description: str
    fields: list                       # [(chave, rótulo)]
    rows: Callable                     # (db, user, options) -> iterável de dicts
    count: Callable                    # (db, user, options) -> int
    manager_only: bool = False
    period: str = ""                   # rótulo do campo usado no período
    options: dict = field(default_factory=dict)   # filtros próprios oferecidos na tela
    available: Callable = None         # (db, user) -> bool


def _period(column, options):
    period = options.get("period") or {}
    conditions = []
    if period.get("from"):
        start = datetime.combine(date.fromisoformat(period["from"]), time.min, ZONE)
        conditions.append(column >= start)
    if period.get("to"):
        end = datetime.combine(date.fromisoformat(period["to"]) + timedelta(days=1), time.min, ZONE)
        conditions.append(column < end)
    return conditions


def _date_period(column, options):
    period = options.get("period") or {}
    conditions = []
    if period.get("from"): conditions.append(column >= date.fromisoformat(period["from"]))
    if period.get("to"): conditions.append(column <= date.fromisoformat(period["to"]))
    return conditions


def _stream(db, query):
    return db.execute(query.execution_options(yield_per=1000))


def _count(db, query):
    return db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0


def _names(db, user):
    return {u.id: u.name for u in db.scalars(select(User).where(User.organization_id == user.organization_id))}


def _has(db, table):
    return inspect(db.connection()).has_table(table)


# ------------------------------------------------------------------------------------------------ fornecedores

def _suppliers_query(db, user, options):
    from app.models.suppliers import Supplier
    query = select(Supplier).where(Supplier.organization_id == user.organization_id, *_period(Supplier.created_at, options))
    if user.role not in MANAGERS:
        query = query.where(Supplier.responsible_user_id == user.id)
    filters = options.get("filters") or {}
    if filters.get("stage"):
        query = query.where(Supplier.stage == filters["stage"])
    if not filters.get("include_archived", True):
        query = query.where(Supplier.archived_at.is_(None))
    # Ficha comercial (filtros por BU, país, região, status e importância). Só filtra: nunca amplia o escopo do perfil.
    commercial = Supplier.data["commercial"]
    if filters.get("bu"):
        bu = str(filters["bu"]).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(cast(commercial["target_bus"], String).like('%"' + bu + '"%', escape="\\"))
    if filters.get("country_code"):
        query = query.where(commercial["country_code"].as_string() == filters["country_code"])
    if filters.get("region"):
        query = query.where(func.lower(commercial["region"].as_string()) == str(filters["region"]).strip().lower())
    if filters.get("relationship_status"):
        query = query.where(commercial["relationship_status"].as_string() == filters["relationship_status"])
    if filters.get("importance"):
        query = query.where(commercial["importance"].as_integer() == int(filters["importance"]))
    return query.order_by(Supplier.name, Supplier.id)


SUPPLIER_FIELDS = [("id", "ID"), ("name", "Nome da empresa"), ("stage", "Etapa"), ("score", "Score"), ("responsible", "Responsável"),
                   ("archived", "Arquivado"), ("legal_name", "Razão social"), ("trade_name", "Nome fantasia"), ("cnpj", "CNPJ"),
                   ("company_registration", "Registro empresarial"), ("country", "País"), ("city", "Cidade"), ("uf", "UF"),
                   ("province", "Estado/província"), ("website", "Site"), ("segment", "Segmento"), ("category", "Categoria"),
                   ("brands", "Marcas"), ("products", "Produtos / linhas"), ("email", "E-mail"), ("email_commercial", "E-mail comercial"),
                   ("phone", "Telefone"), ("whatsapp", "WhatsApp"), ("payment_terms", "Condição de pagamento"),
                   ("average_lead_time", "Lead time"), ("currency", "Moeda"), ("next_action", "Próxima ação"),
                   ("next_action_date", "Prazo da próxima ação"), ("notes", "Observações"), ("origin", "Origem (pesquisa)"),
                   ("approved_by", "Aprovado por"), ("approved_at", "Aprovado em"), ("imported", "Importado por planilha"),
                   ("created_at", "Criado em"), ("updated_at", "Atualizado em"),
                   # Ficha comercial (planilha PPRM03): rótulos legíveis; Classificação, Programação e Fase como na origem.
                   ("country_code", "País (ISO)"), ("region", "Região"), ("target_bus", "BU direcionada"),
                   ("source_event", "Fonte / evento"), ("source_ref", "Identificador da planilha"), ("classification", "Classificação"),
                   ("importance", "Grau de importância"), ("giro_nicho", "Giro/Nicho"), ("software", "Software"),
                   ("market_potential", "Potencial de mercado"), ("programming", "Programação"), ("brazil_presence", "Presença no Brasil"),
                   ("partner_score", "Score do parceiro"), ("maturity", "Maturidade da empresa"),
                   ("relationship_status", "Status do relacionamento"), ("phase", "Fase de atuação"),
                   ("next_actions", "Próximas ações"), ("comments", "Comentários"),
                   ("unrecognized", "Valores da planilha não reconhecidos (para revisão)")]


def _supplier_rows(db, user, options):
    from app.services.suppliers import STAGES
    from app.services.supplier_profile import export_values
    names = _names(db, user)
    for (s,) in _stream(db, _suppliers_query(db, user, options)):
        d = s.data or {}
        origin = d.get("origin") or {}
        approval = d.get("approval") or {}
        yield {"id": s.id, "name": s.name, "stage": STAGES.get(s.stage, s.stage), "score": s.score,
               "responsible": names.get(s.responsible_user_id, ""), "archived": s.archived_at is not None,
               **{k: d.get(k, "") for k in ("legal_name", "trade_name", "cnpj", "company_registration", "country", "city", "uf",
                                            "province", "website", "segment", "category", "brands", "products", "email",
                                            "email_commercial", "phone", "whatsapp", "payment_terms", "average_lead_time",
                                            "currency", "next_action", "next_action_date", "notes")},
               "origin": origin.get("activity_title", "") if origin else "", "approved_by": approval.get("approved_by_name", ""),
               "approved_at": approval.get("approved_at", ""), "imported": bool(d.get("import")),
               "created_at": s.created_at, "updated_at": s.updated_at, **export_values(d)}


def _child_query(db, user, model, options, period_column=None):
    from app.models.suppliers import Supplier
    query = (select(model, Supplier.name).join(Supplier, Supplier.id == model.supplier_id)
             .where(model.organization_id == user.organization_id, Supplier.organization_id == user.organization_id,
                    *_period(period_column if period_column is not None else model.created_at, options)))
    if user.role not in MANAGERS:
        query = query.where(Supplier.responsible_user_id == user.id)
    return query.order_by(Supplier.name, model.created_at, model.id)


def _child_count(model_name):
    def count(db, user, options):
        from app.models import suppliers as models
        return _count(db, _child_query(db, user, getattr(models, model_name), options))
    return count


def _contact_rows(db, user, options):
    from app.models.suppliers import SupplierContact
    for contact, supplier in _stream(db, _child_query(db, user, SupplierContact, options)):
        d = contact.data or {}
        yield {"supplier": supplier, "name": d.get("name", ""), "role": d.get("role", ""), "type": d.get("type", ""),
               "email": d.get("email", ""), "phone": d.get("phone", ""), "whatsapp": d.get("whatsapp", ""),
               "primary": bool(d.get("is_primary")), "notes": d.get("notes", ""), "created_at": contact.created_at}


INTERACTION_LABELS = {"interaction_created": "Interação registrada", "stage_changed": "Etapa alterada", "supplier_created": "Fornecedor criado",
                      "supplier_approved": "Aprovado para a Base ativa", "supplier_imported": "Importado por planilha",
                      "document_uploaded": "Documento adicionado", "task_created": "Tarefa criada", "task_completed": "Tarefa concluída",
                      "meeting_scheduled": "Reunião agendada", "analysis_updated": "Avaliação atualizada",
                      "supplier_origin_linked": "Vinculado a pesquisa de concorrente", "commercial_updated": "Ficha comercial atualizada"}


def _interaction_rows(db, user, options):
    from app.models.suppliers import SupplierInteraction
    names = _names(db, user)
    only = (options.get("filters") or {}).get("only_interactions")
    query = _child_query(db, user, SupplierInteraction, options)
    if only:
        query = query.where(SupplierInteraction.event == "interaction_created")
    for item, supplier in _stream(db, query):
        d = item.data or {}
        yield {"supplier": supplier, "event": INTERACTION_LABELS.get(item.event, item.event), "type": d.get("type", ""),
               "summary": d.get("summary") or d.get("title") or d.get("name") or "", "description": d.get("description", ""),
               "next_step": d.get("next_step", ""), "before": d.get("before", ""), "after": d.get("after", ""),
               "actor": names.get(item.actor_id, ""), "created_at": item.created_at}


def _supplier_task_rows(db, user, options):
    from app.models.suppliers import SupplierTask
    names = _names(db, user)
    for task, supplier in _stream(db, _child_query(db, user, SupplierTask, options)):
        d = task.data or {}
        yield {"supplier": supplier, "title": d.get("title", ""), "description": d.get("description", ""),
               "assignee": names.get(task.assignee_user_id, ""), "due_date": d.get("due_date", ""), "priority": d.get("priority", ""),
               "status": d.get("status", ""), "origin": d.get("origin", ""), "completed_at": d.get("completed_at", ""),
               "created_at": task.created_at}


# ----------------------------------------------------------------------------------------------------- Planner

def _activity_query(db, user, options):
    from app.models.meetings import Activity
    from app.services.meeting_activities import activity_query
    query = activity_query(user).where(Activity.approval != "rejected", *_period(Activity.created_at, options))
    status = (options.get("filters") or {}).get("status")
    if status == "open":
        query = query.where(Activity.status.in_(("todo", "in_progress", "waiting_external", "blocked")))
    elif status == "done":
        query = query.where(Activity.status == "done")
    return query.order_by(Activity.created_at, Activity.id)


def _activity_rows(db, user, options):
    from app.services.planner_hub import item_type
    names = _names(db, user)
    kinds = {"task": "Tarefa", "card": "Card", "meeting": "Reunião", "followup": "Follow-up"}
    for (a,) in _stream(db, _activity_query(db, user, options)):
        d = a.details or {}
        research = d.get("research") or {}
        yield {"id": a.id, "title": a.title, "type": kinds.get(item_type(a), item_type(a)), "status": a.status, "approval": a.approval,
               "assignee": names.get(a.assignee_user_id, ""), "creator": names.get(a.creator_id, ""),
               "due": a.due_at or a.due_date, "priority": d.get("priority", "normal"), "supplier": d.get("supplier_name", ""),
               "origin": d.get("origin", ""), "products": len(d.get("research_product_ids") or []),
               "competitors": ", ".join(research.get("competitors") or []),
               "linked_suppliers": ", ".join(l.get("name", "") for l in d.get("linked_suppliers") or []),
               "description": a.description, "created_at": a.created_at, "completed_at": a.completed_at}


def _meeting_query(db, user, options):
    from app.models.meetings import Meeting
    from app.services.planner_hub import not_container
    query = select(Meeting).where(Meeting.organization_id == user.organization_id, not_container(), *_date_period(Meeting.meeting_date, options))
    if user.role not in MANAGERS:
        query = query.where(Meeting.creator_id == user.id)
    return query.order_by(Meeting.meeting_date.nulls_last(), Meeting.created_at, Meeting.id)


def _meeting_rows(db, user, options):
    names = _names(db, user)
    for (m,) in _stream(db, _meeting_query(db, user, options)):
        meta = m.metadata_confirmed or {}
        schedule = meta.get("schedule") or {}
        people = [p.get("display_name") or p.get("name") or "" for p in (m.participants or []) if isinstance(p, dict)] or schedule.get("participants") or []
        yield {"id": m.id, "title": m.title, "date": m.meeting_date, "time": schedule.get("time", ""),
               "duration": schedule.get("duration_minutes", ""), "partner": m.partner, "opportunity": m.opportunity,
               "supplier": meta.get("supplier_name", ""), "participants": ", ".join(str(p) for p in people),
               "location": schedule.get("location", ""), "origin": meta.get("origin", "transcrição"),
               "creator": names.get(m.creator_id, ""), "created_at": m.created_at}


# ------------------------------------------------------------------------------------------------------- Radar

def _radar_query(db, user, options):
    from app.models.product_radar import RadarEvidence, RadarProduct
    query = select(RadarProduct).where(RadarProduct.organization_id == user.organization_id, *_period(RadarProduct.last_seen_at, options))
    filters = options.get("filters") or {}
    if filters.get("source_id"):
        ids = select(RadarEvidence.product_id).where(RadarEvidence.organization_id == user.organization_id,
                                                     RadarEvidence.source_id == uuid.UUID(filters["source_id"]))
        query = query.where(RadarProduct.id.in_(ids))
    return query.order_by(RadarProduct.title, RadarProduct.id)


def _radar_rows(db, user, options):
    from app.services.radar_equivalence import EQUIVALENCE_LABELS
    from app.services.radar_rank import NOVELTY_LABELS
    for (p,) in _stream(db, _radar_query(db, user, options)):
        yield {"id": p.id, "title": p.title, "brand": p.brand, "manufacturer": p.manufacturer, "model": p.model,
               "part_number": p.part_number, "category": p.category, "source_company": p.source_company, "source_url": p.source_url,
               "image_url": p.image_url, "price": p.price, "currency": p.currency, "comparison_status": p.comparison_status,
               "justification": p.comparison_justification, "novelty": NOVELTY_LABELS.get(p.novelty_kind or "", ""),
               "equivalence": EQUIVALENCE_LABELS.get(p.equivalence_level or "", ""), "segment": p.segment_key or "",
               "sources": p.source_count or "", "specifications": p.specifications or {}, "description": p.description,
               "first_seen_at": p.first_seen_at, "last_seen_at": p.last_seen_at}


def _opportunity_query(db, user, options):
    from app.models.product_radar import RadarOpportunity, RadarProduct
    return (select(RadarOpportunity, RadarProduct).join(RadarProduct, RadarProduct.id == RadarOpportunity.product_id)
            .where(RadarOpportunity.organization_id == user.organization_id, RadarProduct.organization_id == user.organization_id,
                   *_period(RadarOpportunity.created_at, options)).order_by(RadarOpportunity.created_at, RadarOpportunity.id))


def _opportunity_rows(db, user, options):
    names = _names(db, user)
    for o, p in _stream(db, _opportunity_query(db, user, options)):
        yield {"product": p.title, "brand": p.brand, "model": p.model, "part_number": p.part_number, "source_company": p.source_company,
               "source_url": p.source_url, "status": o.status, "priority": o.priority, "responsible": names.get(o.responsible_user_id, ""),
               "notes": o.notes, "created_by": names.get(o.created_by_id, ""), "created_at": o.created_at, "updated_at": o.updated_at}


def _search_query(db, user, options):
    from app.models.product_radar import RadarSearch
    return select(RadarSearch).where(RadarSearch.organization_id == user.organization_id,
                                     *_period(RadarSearch.created_at, options)).order_by(RadarSearch.created_at, RadarSearch.id)


def _search_rows(db, user, options):
    names = _names(db, user)
    for (s,) in _stream(db, _search_query(db, user, options)):
        c, m = s.criteria or {}, s.metrics or {}
        mode = "Catálogo completo" if c.get("full_catalog") else "Concorrente" if c.get("competitor") else "Automática" if c.get("mode") == "auto" else "Sites"
        yield {"id": s.id, "status": s.status, "mode": mode, "keyword": c.get("keyword", ""),
               "segments": ", ".join((c.get("segment_labels") or {}).values()) or ", ".join(c.get("segments") or []),
               "sources": len(c.get("source_ids") or []), "max_products": s.max_products, "pages": m.get("pages", 0),
               "extracted": m.get("extracted", 0), "errors": m.get("errors", 0), "created_by": names.get(s.created_by_id, ""),
               "created_at": s.created_at, "started_at": s.started_at, "finished_at": s.finished_at, "error": s.error}


def _competitor_rows(db, user, options):
    from app.services.commercial_flow import competitors, source_stats
    values = competitors(db, user.organization_id)
    stats = source_stats(db, user.organization_id, [v.id for v in values])
    for v in values:
        c = (v.config or {}).get("competitor") or {}
        yield {"name": v.name, "base_url": v.base_url, "region": v.region, "segment": c.get("segment", ""),
               "catalog_urls": "\n".join((v.config or {}).get("seed_urls") or []), "active": v.active,
               "products": stats.get(v.id, {}).get("products", 0), "last_checked_at": v.last_checked_at, "created_at": v.created_at}


# ---------------------------------------------------------------------------------------------------- catálogos

def catalog_sources(db, user):
    """Catálogos acessíveis: fontes da base publicada (Choice, SAG, Portwell, concorrentes monitorados...)."""
    if not _has(db, "refined_catalog_runs"):
        return {}
    from app.services.refined_catalog_database import database_manifest, source_registry
    manifest = database_manifest(db, user.organization_id)
    return {k: v for k, v in source_registry(manifest).items()} if manifest else {}


def _catalog_query(db, user, options):
    from app.models.refined_catalog import RefinedCatalogItem
    from app.services.refined_catalog_database import database_manifest
    manifest = database_manifest(db, user.organization_id) if _has(db, "refined_catalog_runs") else None
    if not manifest:
        return None
    sources = catalog_sources(db, user)
    wanted = [s for s in ((options.get("filters") or {}).get("sources") or []) if s in sources] or list(sources)
    query = select(RefinedCatalogItem).where(RefinedCatalogItem.run_id == manifest["run_id"], RefinedCatalogItem.source_id.in_(wanted))
    if user.role not in MANAGERS:
        query = query.where(RefinedCatalogItem.public_catalog.is_(True))
    return query.order_by(RefinedCatalogItem.source_id, RefinedCatalogItem.title_search, RefinedCatalogItem.item_id)


def _catalog_rows(db, user, options):
    query = _catalog_query(db, user, options)
    if query is None:
        return
    sources = catalog_sources(db, user)
    internal = user.role in MANAGERS
    for (item,) in _stream(db, query):
        p = item.payload or {}
        prices = [f"{x.get('kind')}: {x.get('amount')}" for x in ((p.get("commercial") or {}).get("prices") or [])
                  if x.get("amount") and (internal or x.get("visibility") != "internal_only")]
        attributes = [f"{a.get('canonical_label') or a.get('raw_name')}: {a.get('raw_value')}" for a in p.get("attribute_observations") or []]
        yield {"source": (sources.get(item.source_id) or {}).get("name", item.source_id), "sku": p.get("sku") or "",
               "record_key": item.record_key, "title": p.get("title_display") or p.get("title_original") or "",
               "brand": p.get("brand_claimed") or "", "family": (p.get("classification") or {}).get("family_label", ""),
               "category": p.get("category_original") or "", "public": item.public_catalog, "prices": " | ".join(prices),
               "attributes": " | ".join(attributes)[:30000], "attribute_count": p.get("attribute_count") or len(attributes)}


def _catalog_count(db, user, options):
    query = _catalog_query(db, user, options)
    return 0 if query is None else _count(db, query)


CATALOG_PREFIX = "catalogo-"
CATALOG_FIELDS = [("source", "Catálogo"), ("sku", "SKU"), ("record_key", "Código do registro"), ("title", "Produto"),
                  ("brand", "Marca"), ("family", "Família"), ("category", "Categoria"), ("public", "Catálogo público"),
                  ("prices", "Preços"), ("attributes", "Atributos"), ("attribute_count", "Qtd. atributos")]


def catalog_dataset(code, name=""):
    """Um conjunto por catálogo da base publicada ("catalogo-<código>"): a mesma consulta de "catalogos", presa a uma fonte."""
    fixed = lambda options: {**options, "filters": {"sources": [code]}}
    kind_name = name or code
    return Dataset(CATALOG_PREFIX + code, f"Catálogo — {kind_name}", "Catálogos",
                   f"Todos os itens do catálogo {kind_name} na base publicada.", CATALOG_FIELDS,
                   lambda db, user, options: _catalog_rows(db, user, fixed(options)),
                   lambda db, user, options: _catalog_count(db, user, fixed(options)))


def catalog_datasets(db, user):
    return [catalog_dataset(code, (info or {}).get("name", "")) for code, info in catalog_sources(db, user).items()
            if len(CATALOG_PREFIX + code) <= 40 and all(c.isalnum() or c in "-_" for c in code)]


def dataset_for(key, db=None, user=None):
    """Conjunto fixo (DATASETS) ou um catálogo da base publicada. Sem db/user (histórico), só o rótulo pelo código."""
    if key in DATASETS:
        return DATASETS[key]
    if not str(key or "").startswith(CATALOG_PREFIX):
        return None
    if db is None or user is None:
        return catalog_dataset(key[len(CATALOG_PREFIX):])
    return next((d for d in catalog_datasets(db, user) if d.key == key), None)


def _offers_query(db, user, options):
    from app.models import Company, Offer
    query = (select(Offer, Company).join(Company, Company.id == Offer.company_id)
             .where(Offer.organization_id == user.organization_id, Company.organization_id == user.organization_id))
    codes = (options.get("filters") or {}).get("companies") or []
    if codes:
        query = query.where(Company.code.in_(codes))
    if user.role not in MANAGERS:
        query = query.where(Offer.excluded_from_analytics.is_(False))
    return query.order_by(Company.code, Offer.external_code, Offer.id)


def _offer_rows(db, user, options):
    for o, c in _stream(db, _offers_query(db, user, options)):
        yield {"company": c.name, "company_type": "Nossa base" if c.company_type == "nossa" else "Concorrência",
               "external_code": o.external_code, "manufacturer_code": o.manufacturer_code, "reference": o.reference,
               "name": o.name_raw, "brand": o.brand_raw, "category": o.category_raw, "subcategory": o.subcategory_raw,
               "availability": o.availability_state, "stock": o.stock_quantity, "unit": o.unit_raw, "source_url": o.source_url,
               "active": o.active, "updated_at": o.updated_at}


def _offer_companies(db, user):
    from app.models import Company
    return [{"code": c.code, "name": c.name, "type": c.company_type} for c in db.scalars(
        select(Company).where(Company.organization_id == user.organization_id, Company.active.is_(True)).order_by(Company.name))]


# ------------------------------------------------------------------------------------------------- registro

def _q(builder):
    return lambda db, user, options: _count(db, builder(db, user, options))


DATASETS = {d.key: d for d in [
    Dataset("fornecedores", "Fornecedores", "Relacionamento", "Ficha de cada fornecedor, etapa, responsável, aprovação e origem.",
            SUPPLIER_FIELDS, _supplier_rows, _q(_suppliers_query), period="Data de cadastro",
            options={"stage": True, "include_archived": True, "bu": True, "country_code": True, "region": True,
                     "relationship_status": True, "importance": True}),
    Dataset("contatos", "Contatos de fornecedores", "Relacionamento", "Pessoas de cada fornecedor.",
            [("supplier", "Fornecedor"), ("name", "Nome"), ("role", "Cargo / setor"), ("type", "Tipo"), ("email", "E-mail"),
             ("phone", "Telefone"), ("whatsapp", "WhatsApp"), ("primary", "Principal"), ("notes", "Observação"), ("created_at", "Criado em")],
            _contact_rows, _child_count("SupplierContact"),
            period="Data de cadastro"),
    Dataset("interacoes", "Interações e histórico de fornecedores", "Relacionamento", "Interações registradas e eventos do histórico.",
            [("supplier", "Fornecedor"), ("event", "Evento"), ("type", "Tipo"), ("summary", "Resumo"), ("description", "Descrição"),
             ("next_step", "Próximo passo"), ("before", "Antes"), ("after", "Depois"), ("actor", "Autor"), ("created_at", "Data")],
            _interaction_rows, _child_count("SupplierInteraction"),
            period="Data do registro", options={"only_interactions": True}),
    Dataset("tarefas_fornecedores", "Tarefas internas de fornecedores", "Relacionamento", "Acompanhamentos criados na ficha do fornecedor.",
            [("supplier", "Fornecedor"), ("title", "Título"), ("description", "Descrição"), ("assignee", "Responsável"),
             ("due_date", "Prazo"), ("priority", "Prioridade"), ("status", "Status"), ("origin", "Origem"),
             ("completed_at", "Concluída em"), ("created_at", "Criada em")],
            _supplier_task_rows, _child_count("SupplierTask"),
            period="Data de criação"),
    Dataset("planner", "Tarefas e acompanhamentos (Planner)", "Gestão", "Tarefas, cards, follow-ups e eventos do Planner.",
            [("id", "ID"), ("title", "Título"), ("type", "Tipo"), ("status", "Status"), ("approval", "Aprovação"), ("assignee", "Responsável"),
             ("creator", "Criado por"), ("due", "Prazo"), ("priority", "Prioridade"), ("supplier", "Fornecedor"), ("origin", "Origem"),
             ("products", "Produtos investigados"), ("competitors", "Concorrentes"), ("linked_suppliers", "Fornecedores identificados"),
             ("description", "Descrição"), ("created_at", "Criado em"), ("completed_at", "Concluído em")],
            _activity_rows, _q(_activity_query), period="Data de criação", options={"status": True}),
    Dataset("reunioes", "Reuniões (metadados)", "Gestão", "Título, data, parceiro e participantes. Sem transcrições nem áudio.",
            [("id", "ID"), ("title", "Título"), ("date", "Data"), ("time", "Horário"), ("duration", "Duração (min)"), ("partner", "Parceiro"),
             ("opportunity", "Oportunidade"), ("supplier", "Fornecedor"), ("participants", "Participantes"), ("location", "Local"),
             ("origin", "Origem"), ("creator", "Criada por"), ("created_at", "Registrada em")],
            _meeting_rows, _q(_meeting_query), period="Data da reunião"),
    Dataset("catalogos", "Catálogos (base publicada)", "Dados", "Itens da base publicada por catálogo (Choice, SAG, Portwell e demais autorizados).",
            [("source", "Catálogo"), ("sku", "SKU"), ("record_key", "Código do registro"), ("title", "Produto"), ("brand", "Marca"),
             ("family", "Família"), ("category", "Categoria"), ("public", "Catálogo público"), ("prices", "Preços"),
             ("attributes", "Atributos"), ("attribute_count", "Qtd. atributos")],
            _catalog_rows, _catalog_count, options={"sources": True}),
    Dataset("ofertas", "Ofertas importadas por empresa", "Dados", "Ofertas do catálogo legado por empresa (códigos preservados).",
            [("company", "Empresa"), ("company_type", "Tipo"), ("external_code", "Código"), ("manufacturer_code", "Código do fabricante"),
             ("reference", "Referência"), ("name", "Produto"), ("brand", "Marca"), ("category", "Categoria"), ("subcategory", "Subcategoria"),
             ("availability", "Disponibilidade"), ("stock", "Estoque"), ("unit", "Unidade"), ("source_url", "URL"), ("active", "Ativa"),
             ("updated_at", "Atualizada em")],
            _offer_rows, _q(_offers_query), options={"companies": True}),
    Dataset("radar_produtos", "Produtos do Radar", "Dados", "Produtos descobertos (inclui concorrentes e catálogos de fabricantes).",
            [("id", "ID"), ("title", "Produto"), ("brand", "Marca"), ("manufacturer", "Fabricante"), ("model", "Modelo"),
             ("part_number", "Código do fabricante"), ("category", "Categoria"), ("source_company", "Empresa / fonte"), ("source_url", "URL"),
             ("image_url", "URL da foto"), ("price", "Preço"), ("currency", "Moeda"), ("comparison_status", "Situação PRM"),
             ("justification", "Justificativa"), ("novelty", "Tipo de oportunidade"), ("equivalence", "Equivalência"),
             ("segment", "Segmento"), ("sources", "Fontes"), ("specifications", "Especificações (JSON)"), ("description", "Descrição"),
             ("first_seen_at", "Primeira coleta"), ("last_seen_at", "Última coleta")],
            _radar_rows, _q(_radar_query), period="Última coleta", options={"source_id": True}),
    Dataset("oportunidades", "Oportunidades comerciais", "Dados", "Oportunidades salvas no Radar.",
            [("product", "Produto"), ("brand", "Marca"), ("model", "Modelo"), ("part_number", "Código do fabricante"),
             ("source_company", "Empresa / fonte"), ("source_url", "URL"), ("status", "Andamento"), ("priority", "Prioridade"),
             ("responsible", "Responsável"), ("notes", "Observações"), ("created_by", "Criada por"), ("created_at", "Criada em"),
             ("updated_at", "Atualizada em")],
            _opportunity_rows, _q(_opportunity_query), period="Data de criação"),
    Dataset("pesquisas", "Histórico de pesquisas do Radar", "Dados", "Pesquisas, coletas de concorrentes e catálogos completos.",
            [("id", "ID"), ("status", "Status"), ("mode", "Modo"), ("keyword", "Palavra-chave"), ("segments", "Segmentos"),
             ("sources", "Fontes"), ("max_products", "Limite"), ("pages", "Páginas"), ("extracted", "Produtos"), ("errors", "Erros"),
             ("created_by", "Criada por"), ("created_at", "Criada em"), ("started_at", "Iniciada em"), ("finished_at", "Finalizada em"),
             ("error", "Erro")],
            _search_rows, _q(_search_query), period="Data de criação"),
    Dataset("concorrentes", "Concorrentes monitorados", "Dados", "Sites de concorrentes cadastrados no Web Scraping.",
            [("name", "Empresa"), ("base_url", "Site"), ("region", "Região"), ("segment", "Segmento"), ("catalog_urls", "URLs de catálogo"),
             ("active", "Ativo"), ("products", "Produtos coletados"), ("last_checked_at", "Última coleta"), ("created_at", "Cadastrado em")],
            _competitor_rows, lambda db, u, o: sum(1 for _ in _competitor_rows(db, u, o))),
    Dataset("qualidade_catalogos", "Qualidade dos Catálogos", "Dados",
            "Auditoria de completude e inconsistências das ofertas (último relatório gerado). Pontuação de presença, não de equivalência.",
            [("id", "ID"), ("catalog", "Catálogo"), ("name", "Produto"), ("manufacturer", "Fabricante"), ("code", "Modelo / código"),
             ("sku", "SKU"), ("category", "Categoria"), ("score", "Pontuação"), ("problems", "Problemas"), ("source_url", "URL"),
             ("audited_at", "Auditado em")],
            lambda db, u, o: _quality_rows(u, o), lambda db, u, o: _quality_count(u, o), manager_only=True,
            options={"problem": True}),
]}


# --------------------------------------------------------------------------------- qualidade dos catálogos
# Lê o MESMO relatório SQLite da página (somente leitura, cursor em lotes): uma central, uma fonte de verdade.

def _quality_report():
    from app.routers.catalog_quality import report_path
    path = report_path()
    return path if path.is_file() else None


def _quality_filters(options):
    problem = (options.get("filters") or {}).get("problem") or ""
    return {"problem": problem, "minimum": 0, "maximum": 100}


def _quality_rows(user, options):
    from app.services import catalog_quality as quality
    path = _quality_report()
    if path is None:
        return
    where, args = quality.criteria(user.organization_id, _quality_filters(options))
    with quality.connect(path) as db:
        audited = json.loads(db.execute("SELECT value FROM metadata").fetchone()[0]).get("created_at", "")
        cursor = db.execute("SELECT p.*, EXISTS(SELECT 1 FROM duplicates d WHERE d.org=p.org AND d.id=p.id) duplicated, "
                            "EXISTS(SELECT 1 FROM similar_names n WHERE n.org=p.org AND n.id=p.id) similar FROM products p WHERE "
                            + where + " ORDER BY p.catalog, p.score, p.id", args)
        while rows := cursor.fetchmany(200):
            for row in rows:
                problems = json.loads(row["problems"]) + (["duplicate"] if row["duplicated"] else []) + (["similar_name"] if row["similar"] else [])
                yield {"id": row["id"], "catalog": row["catalog"], "name": row["name"], "manufacturer": row["manufacturer"],
                       "code": row["code"], "sku": row["sku"], "category": row["category"], "score": row["score"],
                       "problems": "; ".join(quality.LABELS.get(p, p) for p in problems), "source_url": row["source_url"],
                       "audited_at": audited}


def _quality_count(user, options):
    from app.services import catalog_quality as quality
    path = _quality_report()
    if path is None:
        return 0
    where, args = quality.criteria(user.organization_id, _quality_filters(options))
    with quality.connect(path) as db:
        return db.execute("SELECT count(*) FROM products p WHERE " + where, args).fetchone()[0]


def available(db, user):
    """Conjuntos que a pessoa pode exportar (os de tabelas ausentes nesta instalação ficam de fora)."""
    tables = {"fornecedores": "suppliers", "contatos": "supplier_contacts", "interacoes": "supplier_interactions",
              "tarefas_fornecedores": "supplier_tasks", "planner": "activities", "reunioes": "meetings", "catalogos": "refined_catalog_items",
              "ofertas": "offers", "radar_produtos": "radar_products", "oportunidades": "radar_opportunities",
              "pesquisas": "radar_searches", "concorrentes": "radar_sources"}
    out = []
    for d in DATASETS.values():
        if d.manager_only and user.role not in MANAGERS:
            continue
        if d.key == "qualidade_catalogos":
            if _quality_report() is not None:
                out.append(d)
        elif _has(db, tables[d.key]):
            out.append(d)
    if any(d.key == "catalogos" for d in out):
        out.extend(catalog_datasets(db, user))   # um conjunto por catálogo publicado (Portwell, Choice, SinceVision...)
    return out


def _supplier_commercial_options(db, user):
    from app.models.suppliers import Supplier
    from app.services import supplier_profile as profile
    regions = set()
    for (data,) in db.execute(_suppliers_query(db, user, {}).with_only_columns(Supplier.data)):
        region = ((data or {}).get("commercial") or {}).get("region")
        if region: regions.add(region)
    return {"bu": profile.BUS, "relationship_status": profile.STATUS,
            "importance": {str(k): f"{k} — {v}" for k, v in profile.IMPORTANCE.items()},
            "country_code": [{"code": c["code"], "name": c["name"]} for c in profile.countries()], "region": sorted(regions)}


def describe(db, user):
    out = []
    for d in available(db, user):
        options = dict(d.options)
        if options.get("sources"): options["sources"] = [{"code": k, "name": v.get("name", k), "kind": v.get("kind", "")} for k, v in catalog_sources(db, user).items()]
        if options.get("companies"): options["companies"] = _offer_companies(db, user)
        if options.get("stage"):
            from app.services.suppliers import STAGES
            options["stage"] = STAGES
        if options.get("bu"):
            options.update(_supplier_commercial_options(db, user))
        if options.get("problem"):
            from app.services.catalog_quality import LABELS
            options["problem"] = LABELS
        if options.get("source_id"):
            from app.services.commercial_flow import competitors
            options["source_id"] = [{"id": str(c.id), "name": c.name} for c in competitors(db, user.organization_id)]
        out.append({"key": d.key, "label": d.label, "group": d.group, "description": d.description, "period": d.period,
                    "fields": [{"key": k, "label": l} for k, l in d.fields], "options": options})
    return out


def normalize_request(db, user, body):
    """Valida o pedido (conjuntos, campos, filtros, período) contra as permissões; devolve a forma gravada no job."""
    allowed = {d.key: d for d in available(db, user)}
    if body.get("all"):
        if user.role not in MANAGERS:
            raise HTTPException(403, "Exportar tudo exige perfil de gestor ou desenvolvedor.")
        # "Exportar tudo": o conjunto "catalogos" já traz todos os catálogos; os por-catálogo repetiriam as linhas.
        items = [{"key": k, "fields": [], "filters": {}} for k in allowed if not k.startswith(CATALOG_PREFIX)]
    else:
        items = body.get("datasets") or []
    if not items:
        raise HTTPException(422, "Escolha ao menos um conjunto de dados.")
    period = body.get("period") or {}
    for key in ("from", "to"):
        if period.get(key):
            try: date.fromisoformat(period[key])
            except ValueError as exc: raise HTTPException(422, "Período inválido.") from exc
    if period.get("from") and period.get("to") and period["from"] > period["to"]:
        raise HTTPException(422, "A data inicial do período é posterior à final.")
    out, seen = [], set()
    for item in items:
        if item.get("key") in seen:
            continue                      # conjunto repetido no pedido: vale a primeira escolha (sem multiplicar o trabalho)
        seen.add(item.get("key"))
        dataset = allowed.get(item.get("key"))
        if dataset is None:
            raise HTTPException(403, f"Conjunto indisponível para o seu perfil: {item.get('key')}")
        valid = [k for k, _ in dataset.fields]
        fields = [f for f in (item.get("fields") or []) if f in valid] or valid
        if item.get("fields") and len(fields) != len(set(item["fields"])):
            raise HTTPException(422, f"Campo inexistente em {dataset.label}.")
        filters = {}
        raw = item.get("filters") or {}
        for name in dataset.options:
            if name in raw and raw[name] not in (None, "", []):
                filters[name] = raw[name]
        if "problem" in filters:
            from app.services.catalog_quality import LABELS
            if filters["problem"] not in LABELS: raise HTTPException(422, "Tipo de problema inválido.")
        _supplier_filter_check(filters)
        if "source_id" in filters:
            try: uuid.UUID(str(filters["source_id"]))
            except ValueError as exc: raise HTTPException(422, "Concorrente inválido.") from exc
        out.append({"key": dataset.key, "fields": fields, "filters": filters})
    fmt = body.get("format") or "xlsx"
    if fmt not in ("csv", "xlsx", "zip"):
        raise HTTPException(422, "Formato inválido.")
    if fmt == "csv" and len(out) > 1:
        fmt = "zip"                       # vários conjuntos em CSV = um arquivo por módulo no ZIP
    inner = body.get("zip_inner") if body.get("zip_inner") in ("csv", "xlsx") else "csv"
    return {"datasets": out, "period": {k: v for k, v in period.items() if k in ("from", "to") and v}, "format": fmt,
            "zip_inner": inner, "all": bool(body.get("all"))}


def _supplier_filter_check(filters):
    from app.services import supplier_profile as profile
    if "bu" in filters and filters["bu"] not in profile.BUS: raise HTTPException(422, "BU inválida.")
    if "relationship_status" in filters and filters["relationship_status"] not in profile.STATUS:
        raise HTTPException(422, "Status do relacionamento inválido.")
    if "importance" in filters and str(filters["importance"]) not in {str(k) for k in profile.IMPORTANCE}:
        raise HTTPException(422, "Grau de importância inválido.")
    if "country_code" in filters:
        filters["country_code"] = str(filters["country_code"]).upper()
        if not any(c["code"] == filters["country_code"] for c in profile.countries()): raise HTTPException(422, "País inválido.")
    if "region" in filters and len(str(filters["region"])) > 100: raise HTTPException(422, "Região inválida.")


def estimate(db, user, request):
    counts = {}
    for item in request["datasets"]:
        dataset = dataset_for(item["key"], db, user)
        if dataset is None: raise HTTPException(409, "Catálogo não está mais na base publicada; refaça a escolha.")
        counts[item["key"]] = dataset.count(db, user, {**item, "period": request["period"]})
    return {"counts": counts, "total": sum(counts.values())}


# --------------------------------------------------------------------------------------------------- escrita

def _write_csv(path, dataset, fields, rows, progress):
    labels = dict(dataset.fields)
    with path.open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out, delimiter=";", quoting=csv.QUOTE_MINIMAL)
        writer.writerow([labels[f] for f in fields])
        for row in rows:
            writer.writerow([safe(row.get(f)) for f in fields]); progress()


def _sheet_title(label, used):
    base = "".join(c for c in label if c not in "[]:*?/\\")[:28] or "Dados"
    title, n = base, 2
    while title in used:
        title = f"{base[:25]} {n}"; n += 1
    used.add(title)
    return title


def _write_xlsx_sheet(book, title, dataset, fields, rows, progress):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    sheet = book.create_sheet(title=title)
    labels = dict(dataset.fields)
    header = []
    for f in fields:
        cell = WriteOnlyCell(sheet, value=labels[f]); cell.font = Font(bold=True); header.append(cell)
    sheet.append(header)
    for row in rows:
        cells = []
        for f in fields:
            cell = WriteOnlyCell(sheet, value=safe(row.get(f))[:32767])
            cell.number_format = "@"           # texto: preserva zeros à esquerda e códigos longos
            cells.append(cell)
        sheet.append(cells); progress()


def _write_xlsx(path, parts):
    from openpyxl import Workbook
    book = Workbook(write_only=True)
    used = set()
    for dataset, fields, rows, progress in parts:
        _write_xlsx_sheet(book, _sheet_title(dataset.label, used), dataset, fields, rows, progress)
    book.save(path); book.close()


def storage(settings):
    root = Path(settings.export_storage_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def job_dir(settings, job):
    return storage(settings) / str(job.organization_id) / str(job.id)


def run_job(job_id, settings, session_factory=None):
    """Executa um pedido (thread do pool). Nunca deixa arquivo parcial disponível para download."""
    if session_factory is None:
        from app.db import get_engine
        engine = get_engine()
        session_factory = lambda: Session(engine)
    with session_factory() as db:
        job = db.get(DataExportJob, job_id)
        if job is None or job.status != "queued":
            return
        user = db.get(User, job.actor_id)
        folder = job_dir(settings, job)
        try:
            if user is None or not user.active or user.organization_id != job.organization_id:
                raise PermissionError("Usuário inativo ou fora da organização.")
            job.status, job.started_at = "running", now()
            job.progress = {"rows": 0, "datasets": {}, "current": ""}
            db.commit()
            request = job.request
            folder.mkdir(parents=True, exist_ok=True)
            work = folder / "parcial"
            if work.exists(): shutil.rmtree(work)
            work.mkdir()
            state = {"rows": 0, "datasets": {}, "current": "", "last": now()}

            def ticker(key, limit):
                def tick():
                    state["rows"] += 1
                    state["datasets"][key] = state["datasets"].get(key, 0) + 1
                    if state["datasets"][key] > limit:
                        raise OverflowError(f"{dataset_for(key).label}: acima de {limit} linhas; aplique filtros ou período.")
                    if state["rows"] % 2000 == 0 or (now() - state["last"]).total_seconds() > 5:
                        state["last"] = now()
                        with session_factory() as other:
                            other.query(DataExportJob).filter(DataExportJob.id == job_id).update(
                                {"progress": {k: v for k, v in state.items() if k != "last"}, "updated_at": now()})
                            other.commit()
                return tick

            parts = []
            for item in request["datasets"]:
                dataset = dataset_for(item["key"], db, user)
                if dataset is None: raise ValueError("Catálogo não está mais na base publicada; gere a exportação de novo.")
                options = {**item, "period": request.get("period") or {}}
                state["current"] = dataset.label
                parts.append((dataset, item["fields"], dataset.rows(db, user, options), ticker(item["key"], settings.export_max_rows_per_dataset)))
            stamp = now().astimezone(ZONE).strftime("%Y%m%d-%H%M")
            fmt = job.format
            if fmt == "xlsx":
                name = f"prm-exportacao-{stamp}.xlsx"
                _write_xlsx(work / name, parts)
            elif fmt == "csv":
                dataset, fields, rows, progress = parts[0]
                name = f"prm-{dataset.key}-{stamp}.csv"
                _write_csv(work / name, dataset, fields, rows, progress)
            else:
                name = f"prm-exportacao-{stamp}.zip"
                inner = request.get("zip_inner", "csv")
                files = []
                for dataset, fields, rows, progress in parts:
                    part = work / f"{dataset.key}.{inner}"
                    if inner == "csv": _write_csv(part, dataset, fields, rows, progress)
                    else: _write_xlsx(part, [(dataset, fields, rows, progress)])
                    files.append(part)
                manifest = {"gerado_em": now().astimezone(ZONE).isoformat(), "gerado_por": user.name, "organizacao": str(job.organization_id),
                            "periodo": request.get("period") or {}, "conjuntos": [{"arquivo": f"{i['key']}.{inner}", "conjunto": dataset_for(i["key"], db, user).label,
                            "linhas": state["datasets"].get(i["key"], 0), "campos": i["fields"], "filtros": i["filters"]} for i in request["datasets"]],
                            "observacoes": "Textos começando com = + - @ recebem apóstrofo (proteção contra fórmulas). Códigos e SKUs estão como texto."}
                with zipfile.ZipFile(work / name, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for part in files:
                        archive.write(part, part.name)
                    archive.writestr("LEIA-ME.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                for part in files: part.unlink()
            final = folder / name
            os.replace(work / name, final)
            shutil.rmtree(work, ignore_errors=True)
            digest = hashlib.sha256()
            with final.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""): digest.update(chunk)
            db.refresh(job)
            job.status, job.finished_at = "completed", now()
            job.file_name, job.file_size, job.sha256 = name, final.stat().st_size, digest.hexdigest()
            job.expires_at = now() + timedelta(hours=settings.export_retention_hours)
            job.progress = {"rows": state["rows"], "datasets": state["datasets"], "current": ""}
            job.audit = {**(job.audit or {}), "generated_rows": state["rows"]}
            db.commit()
        except Exception as exc:  # o pedido falha inteiro; nada parcial fica para download
            db.rollback()
            shutil.rmtree(folder, ignore_errors=True)
            job = db.get(DataExportJob, job_id)
            job.status, job.finished_at = "failed", now()
            job.error = (str(exc) if isinstance(exc, (OverflowError, PermissionError)) else f"{type(exc).__name__}: falha ao gerar a exportação.")[:500]
            log.exception("exportação %s falhou", job_id)
            db.commit()


def submit(job_id, settings):
    EXECUTOR.submit(run_job, job_id, settings)


def maintenance(db, settings):
    """Expira arquivos vencidos e marca como falhos pedidos presos (processo reiniciado no meio)."""
    moment = now()
    for job in db.scalars(select(DataExportJob).where(DataExportJob.status == "completed", DataExportJob.expires_at < moment).limit(200)):
        shutil.rmtree(job_dir(settings, job), ignore_errors=True)
        job.status = "expired"; job.audit = {**(job.audit or {}), "expired_at": moment.isoformat()}
    stale = moment - timedelta(minutes=STALE_MINUTES)
    for job in db.scalars(select(DataExportJob).where(DataExportJob.status.in_(("queued", "running")), DataExportJob.updated_at < stale).limit(200)):
        shutil.rmtree(job_dir(settings, job), ignore_errors=True)
        job.status, job.error, job.finished_at = "failed", "Interrompida (o serviço foi reiniciado). Gere novamente.", moment
    db.commit()


def serialize(job, names=None):
    request = job.request or {}
    return {"id": str(job.id), "status": job.status, "format": job.format, "file_name": job.file_name, "file_size": job.file_size,
            "sha256": job.sha256, "error": job.error, "progress": job.progress or {}, "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None, "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            "expires_at": job.expires_at.isoformat() if job.expires_at else None, "estimate": (job.audit or {}).get("estimate", {}),
            "datasets": [{"key": d["key"], "label": getattr(dataset_for(d["key"]), "label", d["key"]), "fields": len(d.get("fields") or []),
                          "filters": d.get("filters") or {}} for d in request.get("datasets") or []],
            "period": request.get("period") or {}, "all": bool(request.get("all")),
            "downloads": len((job.audit or {}).get("downloads") or []), "actor": (names or {}).get(job.actor_id, "")}
