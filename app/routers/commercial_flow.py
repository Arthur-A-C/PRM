"""Web Scraping de Concorrentes e envio ao Planner (reaproveita fontes, coletas e worker do Radar de Produtos)."""
import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.models.identity import User
from app.models.product_radar import RadarSource
from app.services import commercial_flow as flow
from app.services import radar_service
from app.services.access import MANAGERS, require_management
from app.services.radar_extract import canonical_url
from app.services.security import secrets_match
from app.services.supplier_web import normalize_url

router = APIRouter(prefix="/api/v1/comercial", tags=["Fluxo comercial"])


def csrf_guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "Token CSRF inválido.")


WRITE = [Depends(csrf_guard)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CompetitorInput(Strict):
    name: str = Field(min_length=2, max_length=200)
    base_url: str = Field(min_length=4, max_length=1000)
    region: str = Field(default="Brasil", max_length=100)
    segment: str = Field(default="", max_length=200)
    notes: str = Field(default="", max_length=2000)
    catalog_urls: list[str] = Field(default_factory=list, max_length=100)
    rate_limit_seconds: int = Field(default=3, ge=1, le=60)
    active: bool = True
    # Do que é este web scraping: site de um concorrente ou de um fornecedor.
    kind: Literal["concorrente", "fornecedor"] = "concorrente"


class CollectInput(Strict):
    keyword: str = Field(default="", max_length=120)
    # Omitido = site inteiro (todos os produtos, até competitor_max_products). Mantido para chamadas antigas.
    max_products: int | None = Field(default=None, ge=1, le=60000)


class TasksInput(Strict):
    product_ids: list[uuid.UUID] = Field(min_length=1, max_length=flow.MAX_PRODUCTS_PER_REQUEST)
    assignee_user_id: uuid.UUID | None = None
    due_date: date | None = None
    no_deadline_accepted: bool = False
    priority: Literal["baixa", "normal", "alta"] = "normal"
    objective: str = Field(default="Pesquisar fornecedores internacionais para os produtos selecionados.", max_length=1000)
    notes: str = Field(default="", max_length=4000)
    title: str = Field(default="", max_length=240)
    mode: Literal["grouped", "per_product"] = "grouped"
    # review: devolve 409 com as tarefas abertas iguais; skip: cria só para os produtos sem tarefa; create: cria mesmo assim.
    duplicate_policy: Literal["review", "skip", "create"] = "review"


class PreviewInput(Strict):
    product_ids: list[uuid.UUID] = Field(min_length=1, max_length=flow.MAX_PRODUCTS_PER_REQUEST)
    assignee_user_id: uuid.UUID | None = None


def _source_values(body):
    try: base = normalize_url(body.base_url)
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc
    urls = []
    for raw in body.catalog_urls:
        if not raw.strip(): continue
        value = canonical_url(raw.strip(), base)
        if not value: raise HTTPException(422, f"URL de catálogo inválida: {raw[:120]}")
        urls.append(value)
    return base, list(dict.fromkeys(urls))


@router.get("/config")
def config(db: DbSession, auth: CurrentAuth, settings: AppSettings):
    users = db.scalars(select(User).where(User.organization_id == auth.user.organization_id, User.active.is_(True)).order_by(User.name))
    return {"manager": auth.user.role in MANAGERS, "user_id": str(auth.user.id), "max_products": settings.competitor_max_products,
            "max_collect_minutes": settings.competitor_max_search_seconds // 60,
            "max_products_per_request": flow.MAX_PRODUCTS_PER_REQUEST, "max_tasks_per_request": flow.MAX_TASKS_PER_REQUEST,
            "users": [{"id": str(u.id), "name": u.name} for u in users if auth.user.role in MANAGERS or u.id == auth.user.id],
            "brave_used": False}


@router.get("/concorrentes")
def list_competitors(db: DbSession, auth: CurrentAuth):
    values = flow.competitors(db, auth.user.organization_id)
    stats = flow.source_stats(db, auth.user.organization_id, [v.id for v in values])
    return {"items": [flow.serialize_competitor(v, stats.get(v.id), flow.source_searches(db, auth.user.organization_id, v.id, 1))
                      for v in values]}


@router.post("/concorrentes", dependencies=WRITE, status_code=201)
def create_competitor(body: CompetitorInput, db: DbSession, auth: CurrentAuth):
    require_management(auth.user)
    base, urls = _source_values(body)
    existing = db.scalar(select(RadarSource).where(RadarSource.organization_id == auth.user.organization_id, RadarSource.base_url == base))
    if existing:
        raise HTTPException(409, {"code": "exists", "message": "Este site já está cadastrado no Radar.", "id": str(existing.id),
                                  "competitor": flow.is_competitor(existing)})
    value = RadarSource(organization_id=auth.user.organization_id, name=body.name, base_url=base, region=body.region,
                        active=body.active, rate_limit_seconds=body.rate_limit_seconds,
                        config={"seed_urls": urls, "sitemap_url": "", "follow_links": True,
                                "competitor": {"segment": body.segment, "notes": body.notes, "kind": body.kind,
                                               "created_by": str(auth.user.id)}})
    db.add(value); db.commit(); db.refresh(value)
    return flow.serialize_competitor(value)


@router.put("/concorrentes/{identifier}", dependencies=WRITE)
def update_competitor(identifier: uuid.UUID, body: CompetitorInput, db: DbSession, auth: CurrentAuth):
    require_management(auth.user)
    value = flow.competitor_scope(db, auth.user.organization_id, identifier)
    base, urls = _source_values(body)
    if db.scalar(select(RadarSource.id).where(RadarSource.organization_id == auth.user.organization_id, RadarSource.base_url == base,
                                              RadarSource.id != identifier)):
        raise HTTPException(409, "Este site já está cadastrado no Radar.")
    config = dict(value.config or {})
    competitor = {**(config.get("competitor") or {}), "segment": body.segment, "notes": body.notes, "kind": body.kind}
    config.update(seed_urls=urls, follow_links=True, competitor=competitor)
    value.name, value.base_url, value.region, value.active = body.name, base, body.region, body.active
    value.rate_limit_seconds, value.config = body.rate_limit_seconds, config
    db.commit(); db.refresh(value)
    stats = flow.source_stats(db, auth.user.organization_id, [value.id])
    return flow.serialize_competitor(value, stats.get(value.id), flow.source_searches(db, auth.user.organization_id, value.id, 1))


@router.get("/concorrentes/{identifier}")
def competitor_detail(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    value = flow.competitor_scope(db, auth.user.organization_id, identifier)
    stats = flow.source_stats(db, auth.user.organization_id, [value.id])
    searches = flow.source_searches(db, auth.user.organization_id, value.id, 10)
    return {**flow.serialize_competitor(value, stats.get(value.id), searches),
            "searches": [flow.serialize_search_brief(s) for s in searches]}


@router.post("/concorrentes/{identifier}/coletas", dependencies=WRITE, status_code=202)
def collect(identifier: uuid.UUID, body: CollectInput, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    """Coleta pública pelo worker do Radar (mesmo extrator, robots.txt, intervalos, SSRF, 429). Sem buscador pago."""
    require_management(auth.user)
    value = flow.competitor_scope(db, auth.user.organization_id, identifier)
    if not value.active: raise HTTPException(409, "Reative o concorrente antes de coletar.")
    limit = settings.competitor_max_products
    if body.max_products is not None and body.max_products > limit:
        raise HTTPException(422, f"Limite de {limit} produtos por coleta.")
    criteria = {"mode": "sites", "competitor": True, "segment": "", "category": "", "keyword": body.keyword, "brand": "",
                "region": value.region or "Brasil", "automatic_catalog": False, "use_ai": False, "segments": [],
                "strategy": "mixed", "full_catalog": False, "full_site": True}
    try: search, created = radar_service.create_search(db, auth.user, criteria, [value.id], body.max_products or limit)
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc
    return {**flow.serialize_search_brief(search), "created": created}


@router.get("/concorrentes/{identifier}/produtos")
def competitor_products(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth, q: str = Query("", max_length=120),
                        search_id: uuid.UUID | None = None, page: int = Query(1, ge=1, le=10000), page_size: int = Query(24, ge=1, le=100),
                        only_new: bool = False):
    value = flow.competitor_scope(db, auth.user.organization_id, identifier)
    if search_id:
        try: radar_service.search_scope(db, auth.user.organization_id, search_id)
        except LookupError as exc: raise HTTPException(404, str(exc)) from exc
    return flow.competitor_products(db, auth.user, value, q, search_id, page, page_size, only_new)


@router.get("/concorrentes/{identifier}/produtos/ids")
def competitor_product_ids(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth, q: str = Query("", max_length=120),
                           search_id: uuid.UUID | None = None, only_new: bool = False):
    """"Selecionar todos" do filtro atual (todas as páginas), até o limite de produtos de um envio."""
    value = flow.competitor_scope(db, auth.user.organization_id, identifier)
    if search_id:
        try: radar_service.search_scope(db, auth.user.organization_id, search_id)
        except LookupError as exc: raise HTTPException(404, str(exc)) from exc
    return flow.competitor_product_ids(db, auth.user, value, q, search_id, only_new)


@router.get("/produtos/{identifier}")
def product(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    """Produto com todas as fontes de concorrentes, a correspondência com o nosso catálogo e o rastro comercial."""
    products = flow.research_products(db, auth.user, [identifier])
    from app.models.product_radar import RadarMatch
    match = db.scalar(select(RadarMatch).where(RadarMatch.organization_id == auth.user.organization_id, RadarMatch.product_id == identifier))
    evidence = flow._evidence_by_product(db, auth.user.organization_id, [identifier]).get(identifier, [])
    trace = flow.product_trace(db, auth.user, [identifier]).get(str(identifier))
    return flow.serialize_competitor_product(products[0], evidence, match, trace)


@router.post("/planner/previa", dependencies=WRITE)
def tasks_preview(body: PreviewInput, db: DbSession, auth: CurrentAuth):
    """Antes de criar: tarefas abertas iguais (mesmo produto e responsável) para revisão."""
    from app.services.planner_hub import eligible_assignee
    flow.research_products(db, auth.user, body.product_ids)
    assignee = eligible_assignee(db, auth.user, body.assignee_user_id)
    found = flow.duplicates(db, auth.user, body.product_ids, assignee.id)
    duplicated = {p for d in found for p in d["product_ids"]}
    return {"duplicates": found, "duplicated_product_ids": sorted(duplicated), "new_product_ids": [str(p) for p in body.product_ids if str(p) not in duplicated],
            "assignee": assignee.name}


@router.post("/planner/tarefas", dependencies=WRITE, status_code=201)
def create_tasks(body: TasksInput, db: DbSession, auth: CurrentAuth):
    result = flow.create_research_tasks(db, auth.user, body)
    db.commit()
    return result


@router.get("/tarefas/{identifier}/vinculos")
def task_links(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    activity = flow.research_activity(db, auth.user, identifier)
    return flow.activity_links(db, auth.user, activity)


class AddProductsInput(Strict):
    product_ids: list[uuid.UUID] = Field(min_length=1, max_length=flow.MAX_PRODUCTS_PER_REQUEST)


@router.post("/tarefas/{identifier}/produtos", dependencies=WRITE)
def reuse_task(identifier: uuid.UUID, body: AddProductsInput, db: DbSession, auth: CurrentAuth):
    """Duplicidade: reaproveita a tarefa aberta existente, acrescentando os produtos selecionados."""
    result = flow.add_products_to_task(db, auth.user, identifier, body.product_ids)
    db.commit()
    return result


class LinkInput(Strict):
    supplier_id: uuid.UUID
    product_ids: list[uuid.UUID] = Field(default_factory=list, max_length=flow.MAX_PRODUCTS_PER_REQUEST)


@router.post("/tarefas/{identifier}/fornecedores", dependencies=WRITE)
def link_existing_supplier(identifier: uuid.UUID, body: LinkInput, db: DbSession, auth: CurrentAuth):
    """Vincula um fornecedor JÁ cadastrado à tarefa (não muda a etapa dele)."""
    from app.services import suppliers as supplier_service
    supplier = supplier_service.scope(db, auth.user, body.supplier_id, lock=True)
    if (supplier.data or {}).get("origin", {}).get("activity_id") not in (None, str(identifier)):
        raise HTTPException(409, "Este fornecedor já está vinculado a outra pesquisa.")
    flow.link_supplier_origin(db, auth.user, supplier, identifier, body.product_ids)
    supplier_service.touch(supplier)
    db.commit()
    return flow.supplier_brief(supplier)
