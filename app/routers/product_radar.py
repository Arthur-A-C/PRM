"""Authenticated Product Radar API. No endpoint writes to WooCommerce or catalog products."""
import csv
import io
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from openpyxl import Workbook
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, or_, select

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.models.identity import User
from app.models.product_radar import RadarEvidence, RadarHistory, RadarMatch, RadarOpportunity, RadarProduct, RadarSearch, RadarSource
from app.services.access import MANAGERS, require_management
from app.models.refined_catalog import RefinedCatalogItem
from app.services.radar_compare import catalog_scope as compare_scope
from app.services.radar_equivalence import EQUIVALENCE_LABELS, family_labels, item_family
from app.services.radar_extract import canonical_url
from app.services.radar_catalogs import adapter_info as catalog_adapters
from app.services.catalog_comparison.report import safe_cell as _safe_csv_cell
from app.services import radar_service as service
from app.services import radar_profile
from app.services.radar_rank import NOVELTY_LABELS
from app.services.radar_search import provider_status
from app.services.security import secrets_match
from app.services.supplier_web import normalize_url

router = APIRouter(prefix="/api/v1/radar", tags=["Radar de Produtos"])


def csrf_guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "Token CSRF inválido.")


WRITE = [Depends(csrf_guard)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SourceInput(Strict):
    name: str = Field(min_length=2, max_length=200)
    base_url: str = Field(min_length=4, max_length=1000)
    region: str = Field(default="Brasil", max_length=100)
    active: bool = True
    rate_limit_seconds: int = Field(default=2, ge=0, le=60)
    seed_urls: list[str] = Field(default_factory=list, max_length=250)
    sitemap_url: str = Field(default="", max_length=1000)


class SearchInput(Strict):
    segment: str = Field(default="", max_length=120)
    category: str = Field(default="", max_length=120)
    keyword: str = Field(default="", max_length=120)
    brand: str = Field(default="", max_length=120)
    region: str = Field(default="Brasil", max_length=100)
    max_products: int = Field(default=50, ge=1, le=50)
    automatic_catalog: bool = False
    use_ai: bool = False
    source_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    # "auto": o PRM gera as consultas a partir do catálogo e descobre sites (nenhum campo obrigatório).
    # "sites": pesquisa direcionada às fontes cadastradas (modo secundário, comportamento anterior).
    mode: Literal["auto", "sites"] = "sites"
    segments: list[str] = Field(default_factory=list, max_length=40)
    # Objetivo da busca automática: "mixed" = consultas de equivalência (atributos críticos do que vendemos) + descoberta.
    strategy: Literal["mixed", "equivalents", "discovery"] = "mixed"
    # Busca automática: orçamento de consultas e o plano confirmado na prévia (obrigatório para iniciar).
    max_queries: int | None = Field(default=None, ge=1, le=30)
    plan_id: str = Field(default="", max_length=64)
    confirm_uncovered: bool = False
    # Fontes "catálogo de fabricante": coleta TODOS os produtos públicos do catálogo (limite próprio, sem filtro de termos).
    full_catalog: bool = False


class PlanInput(Strict):
    segments: list[str] = Field(default_factory=list, max_length=40)
    strategy: Literal["mixed", "equivalents", "discovery"] = "mixed"
    max_queries: int | None = Field(default=None, ge=1, le=30)
    max_products: int = Field(default=50, ge=1, le=50)


class ExclusionsInput(Strict):
    excluded: list[str] = Field(default_factory=list, max_length=60)


class OpportunityInput(Strict):
    status: Literal["new", "analyzing", "interesting", "quotation", "approved", "discarded"] = "new"
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    notes: str = Field(default="", max_length=5000)
    responsible_user_id: uuid.UUID | None = None


def error(exc, status=404):
    raise HTTPException(status, str(exc)) from exc


@router.get("/config")
def config(db: DbSession, auth: CurrentAuth, settings: AppSettings):
    users = list(db.scalars(select(User).where(User.organization_id == auth.user.organization_id,
        User.active.is_(True)).order_by(User.name)))
    search_provider = {**provider_status(settings), "used_today": service.queries_used_today(db)}
    return {"manager": auth.user.role in MANAGERS, "max_products": settings.radar_max_products,
            "catalog_max_products": settings.radar_catalog_max_products, "catalog_manufacturers": catalog_adapters(),
            "max_queries_per_search": settings.radar_brave_max_queries_per_search,
            "general_search_available": search_provider["configured"], "search_provider": search_provider,
            "novelty_labels": NOVELTY_LABELS, "phases": service.PHASES, "strategies": radar_profile.STRATEGIES,
            "equivalence_labels": EQUIVALENCE_LABELS,
            "ai_available": settings.radar_ai_enabled and bool(settings.radar_ai_model),
            "coverage_message": ("Busca automática ativa: o PRM gera consultas a partir do catálogo e descobre sites brasileiros "
                                 "pelo buscador configurado. A cobertura depende do buscador e dos sites que permitem coleta; "
                                 "não representa a internet inteira." if search_provider["configured"]
                else "Busca automática indisponível: nenhum provedor de busca configurado. Um administrador deve definir "
                     "PRM_RADAR_BRAVE_API_KEY. Sem isso, apenas sites informados manualmente podem ser analisados; "
                     "nenhum resultado é simulado."),
            "users": [{"id": str(u.id), "name": u.name, "role": u.role} for u in users],
            "statuses": service.STATUSES, "priorities": service.PRIORITIES}


def _selected_search(db, auth, search_id):
    """Pesquisa escolhida no histórico: precisa ser DESTA organização (404 caso contrário, nunca dados de outra)."""
    if search_id is None: return None
    try: return service.search_scope(db, auth.user.organization_id, search_id)
    except LookupError as exc: error(exc)


@router.get("/overview")
def overview(db: DbSession, auth: CurrentAuth, search_id: uuid.UUID | None = None):
    """Indicadores acumulados; com ``search_id``, os produtos, equivalentes, novidades, oportunidades e fontes SÓ daquela
    pesquisa (catálogo e segmentos continuam sendo do perfil)."""
    general = service.overview(db, auth.user.organization_id)
    search = _selected_search(db, auth, search_id)
    if search is None: return general
    scoped = service.search_overview(db, auth.user.organization_id, search)
    return {**general, **scoped, "catalog_items": general["catalog_items"], "segments": general["segments"]}


@router.get("/sources")
def sources(db: DbSession, auth: CurrentAuth):
    values = db.scalars(select(RadarSource).where(RadarSource.organization_id == auth.user.organization_id)
                        .order_by(RadarSource.active.desc(), RadarSource.name)).all()
    return {"items": [service.serialize_source(x) for x in values]}


def source_values(body):
    try: base = normalize_url(body.base_url)
    except ValueError as exc: error(exc, 422)
    seeds = []
    for raw in body.seed_urls:
        value = canonical_url(raw, base)
        if not value: raise HTTPException(422, "URL semente inválida.")
        seeds.append(value)
    sitemap = canonical_url(body.sitemap_url, base) if body.sitemap_url else ""
    return base, {"seed_urls": seeds, "sitemap_url": sitemap}


@router.post("/sources", dependencies=WRITE, status_code=201)
def create_source(body: SourceInput, db: DbSession, auth: CurrentAuth):
    require_management(auth.user); base, configuration = source_values(body)
    if db.scalar(select(RadarSource.id).where(RadarSource.organization_id == auth.user.organization_id,
                                               RadarSource.base_url == base)):
        raise HTTPException(409, "Este site já está cadastrado nesta organização.")
    value = RadarSource(organization_id=auth.user.organization_id, name=body.name, base_url=base,
        region=body.region, active=body.active, rate_limit_seconds=body.rate_limit_seconds, config=configuration)
    db.add(value); db.commit(); db.refresh(value); return service.serialize_source(value)


@router.put("/sources/{identifier}", dependencies=WRITE)
def update_source(identifier: uuid.UUID, body: SourceInput, db: DbSession, auth: CurrentAuth):
    require_management(auth.user)
    try: value = service.source_scope(db, auth.user.organization_id, identifier)
    except LookupError as exc: error(exc)
    base, configuration = source_values(body)
    duplicate = db.scalar(select(RadarSource.id).where(RadarSource.organization_id == auth.user.organization_id,
        RadarSource.base_url == base, RadarSource.id != identifier))
    if duplicate: raise HTTPException(409, "Este site já está cadastrado nesta organização.")
    value.name, value.base_url, value.region = body.name, base, body.region
    adapter = (value.config or {}).get("catalog_adapter")
    if adapter: configuration["catalog_adapter"] = adapter          # a edição do site não desliga o catálogo do fabricante
    value.active, value.rate_limit_seconds, value.config = body.active, body.rate_limit_seconds, configuration
    db.commit(); db.refresh(value); return service.serialize_source(value)


@router.get("/manufacturers")
def manufacturers(db: DbSession, auth: CurrentAuth, settings: AppSettings):
    """Fabricantes com coleta do catálogo completo (adaptador próprio) e a fonte já cadastrada, se houver."""
    sources = {(x.config or {}).get("catalog_adapter"): x for x in db.scalars(select(RadarSource).where(
        RadarSource.organization_id == auth.user.organization_id))}
    return {"max_products": settings.radar_catalog_max_products, "max_pages": settings.radar_catalog_max_pages,
            "items": [{**info, "source": service.serialize_source(sources[info["code"]]) if info["code"] in sources else None}
                      for info in catalog_adapters()]}


@router.post("/manufacturers/{code}/source", dependencies=WRITE, status_code=201)
def enable_manufacturer(code: str, db: DbSession, auth: CurrentAuth):
    """Cadastra (ou reativa) a fonte do fabricante ligada ao adaptador de catálogo. Não inicia coleta."""
    require_management(auth.user)
    info = next((x for x in catalog_adapters() if x["code"] == code), None)
    if info is None: raise HTTPException(404, "Fabricante sem adaptador de catálogo.")
    base = normalize_url(info["base_url"])
    value = db.scalar(select(RadarSource).where(RadarSource.organization_id == auth.user.organization_id,
                                                RadarSource.base_url == base))
    if value is None:
        value = RadarSource(organization_id=auth.user.organization_id, name=info["name"], base_url=base, region="Global",
                            active=True, rate_limit_seconds=2, config={"catalog_adapter": code, "seed_urls": [], "sitemap_url": ""})
        db.add(value)
    else:
        value.active = True
        value.config = {**(value.config or {}), "catalog_adapter": code}
    db.commit(); db.refresh(value); return service.serialize_source(value)


class CatalogPublishInput(Strict):
    preview_token: str = Field(min_length=64, max_length=64)


@router.get("/manufacturers/{code}/catalogo/previa")
def manufacturer_catalog_preview(code: str, db: DbSession, auth: CurrentAuth):
    """Prévia (sem gravar) dos produtos coletados do fabricante que entrariam no catálogo."""
    require_management(auth.user)
    from app.services import manufacturer_catalog
    return manufacturer_catalog.preview(db, auth.user, code)


@router.post("/manufacturers/{code}/catalogo/publicar", dependencies=WRITE)
def manufacturer_catalog_publish(code: str, body: CatalogPublishInput, db: DbSession, auth: CurrentAuth):
    """Publicar produtos no catálogo: adiciona só os novos (nada é sobrescrito), pela importação de catálogos existente."""
    require_management(auth.user)
    from app.services import manufacturer_catalog
    try:
        result = manufacturer_catalog.publish(db, auth.user, code, body.preview_token)
        db.commit()
        return result
    except HTTPException:
        db.rollback(); raise
    except ValueError as exc:
        db.rollback(); raise HTTPException(422, str(exc)) from exc


@router.get("/manufacturers/{code}/catalogo-comparador.csv")
def manufacturer_catalog_comparator(code: str, db: DbSession, auth: CurrentAuth):
    """Arquivo de entrada do Comparador de catálogos (formato prm-catalogo-fabricante-1)."""
    require_management(auth.user)
    from app.services import manufacturer_catalog
    content, name = manufacturer_catalog.comparator_file(db, auth.user, code)
    return Response(content, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={name}", "Cache-Control": "no-store"})


def _profile_payload(db, auth, settings, value):
    excluded = set(value.excluded or []) if value else set()
    segments = [{**seg, "excluded": seg["key"] in excluded, "queries": radar_profile.segment_queries(seg)[:5],
                 "equivalence_queries": [q["query"] for q in radar_profile.equivalence_queries(seg)],
                 "group": radar_profile.segment_group(seg), "equivalence_ready": bool(seg.get("anchors"))}
                for seg in ((value.data or {}).get("segments", []) if value else [])]
    return {"profile": None if value is None else {
                "run_id": value.run_id, "generated_at": value.generated_at, "catalog_items": value.data.get("catalog_items", 0),
                "segments": segments, "brands": value.data.get("brands", []), "excluded": sorted(excluded)},
            "manager": auth.user.role in MANAGERS,
            "search_provider": {**provider_status(settings), "used_today": service.queries_used_today(db)}}


@router.get("/profile")
def profile(db: DbSession, auth: CurrentAuth, settings: AppSettings):
    """Perfil de mercado derivado do catálogo próprio publicado; criado na primeira consulta, se ainda não existir."""
    value = radar_profile.get_profile(db, auth.user.organization_id)
    if value is None:
        value = radar_profile.refresh_profile(db, auth.user.organization_id); db.commit()
    return _profile_payload(db, auth, settings, value)


@router.post("/profile/refresh", dependencies=WRITE)
def refresh_profile(db: DbSession, auth: CurrentAuth, settings: AppSettings):
    require_management(auth.user)
    value = radar_profile.refresh_profile(db, auth.user.organization_id, auth.user.id, force=True); db.commit()
    if value is None: raise HTTPException(409, "Não há catálogo próprio publicado para gerar o perfil de mercado.")
    reranked = service.rerank_products(db, auth.user.organization_id); db.commit()   # sem rede; só recalcula
    return {**_profile_payload(db, auth, settings, value), "reranked": reranked}


@router.put("/profile/exclusions", dependencies=WRITE)
def profile_exclusions(body: ExclusionsInput, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    require_management(auth.user)
    value = radar_profile.refresh_profile(db, auth.user.organization_id)
    if value is None: raise HTTPException(409, "Não há catálogo próprio publicado para gerar o perfil de mercado.")
    keys = {seg["key"] for seg in value.data.get("segments", [])}
    unknown = set(body.excluded) - keys
    if unknown: raise HTTPException(422, "Segmento desconhecido para esta organização.")
    if keys and set(body.excluded) >= keys: raise HTTPException(422, "Mantenha ao menos um segmento ativo.")
    value.excluded, value.updated_by_id = sorted(set(body.excluded)), auth.user.id
    db.commit(); db.refresh(value)
    return _profile_payload(db, auth, settings, value)


def _segment_plan(db, auth, settings, segments, strategy, max_queries, max_products):
    """Valida a seleção (organização, perfil real, permissão, limites) e monta o plano SEM chamar o buscador."""
    require_management(auth.user)
    if max_products > settings.radar_max_products: raise HTTPException(422, f"Limite de {settings.radar_max_products} produtos por pesquisa.")
    value = radar_profile.refresh_profile(db, auth.user.organization_id); db.commit()
    if value is None or not value.data.get("segments"):
        raise HTTPException(409, "Não há catálogo próprio publicado com segmentos suficientes para a busca automática.")
    selected = list(dict.fromkeys(segments))
    if not selected: raise HTTPException(422, "Selecione ao menos um segmento para pesquisar.")
    labels = {seg["key"]: seg["label"] for seg in value.data["segments"]}      # só o perfil DESTA organização
    if set(selected) - set(labels): raise HTTPException(422, "Segmento desconhecido para esta organização.")
    excluded = [labels[k] for k in selected if k in set(value.excluded or [])]
    if excluded: raise HTTPException(422, "Segmento desativado no Perfil de mercado: " + ", ".join(excluded) + ".")
    per_search, daily = settings.radar_brave_max_queries_per_search, settings.radar_brave_daily_query_limit
    requested = max_queries or per_search
    if requested > per_search: raise HTTPException(422, f"O limite é de {per_search} consultas por pesquisa.")
    used, reserved = service.queries_used_today(db), service.queries_reserved(db)
    remaining = max(0, daily - used - reserved)
    budget = min(requested, remaining)
    plan = radar_profile.plan_queries(value, budget, selected, strategy)
    warnings = []
    if remaining < requested:
        warnings.append(f"Restam {remaining} consulta(s) hoje (limite diário de {daily}); o plano usa {budget}.")
    if plan["uncovered"]:
        warnings.append(f"O orçamento de {budget} consulta(s) não alcança os {len(selected)} segmentos escolhidos: "
                        f"{len(plan['uncovered'])} ficam sem consulta nesta pesquisa ({', '.join(plan['uncovered'][:6])}"
                        f"{'…' if len(plan['uncovered']) > 6 else ''}). Reduza a seleção, aumente as consultas ou confirme "
                        "para que recebam consultas nas próximas pesquisas (rodízio).")
    fallback = [x["label"] for x in plan["segments"] if x["fallback"] and x["queries"]]
    if fallback:
        warnings.append("Sem perfil técnico de equivalência: " + ", ".join(fallback) + ". Esses segmentos usam consultas "
                        "pelo tipo de produto; a comparação ponderada continua decidindo o que é equivalente.")
    provider = provider_status(settings)
    if not provider["configured"]:
        warnings.append("Prévia apenas: " + provider["message"] + " Sem isso a pesquisa não pode ser iniciada.")
    if budget and plan["total"] < budget:
        warnings.append(f"Os segmentos escolhidos geram {plan['total']} consulta(s) distintas; o restante do orçamento não será usado.")
    return value, plan, {
        "plan_id": plan["plan_id"], "strategy": strategy, "strategy_label": radar_profile.STRATEGIES[strategy],
        "segments": plan["segments"], "uncovered": plan["uncovered"], "total": plan["total"], "budget": budget,
        "requested": requested, "max_products": max_products, "per_search": per_search, "daily_limit": daily,
        "used_today": used, "reserved": reserved, "remaining_today": remaining, "remaining_after": max(0, remaining - plan["total"]),
        "estimated_cost_usd": round(plan["total"] * settings.radar_brave_cost_per_request_usd, 4),
        "cost_per_request_usd": settings.radar_brave_cost_per_request_usd, "provider": provider_status(settings),
        "queries": [{"segment": labels.get(q["segment"], q["segment"]), "query": q["query"], "kind": q["kind"]}
                    for q in plan["queries"]],
        "requires_confirmation": bool(plan["uncovered"]), "warnings": warnings,
        "can_start": bool(plan["total"]) and provider_status(settings)["configured"]}


@router.post("/searches/plan", dependencies=WRITE)
def search_plan(body: PlanInput, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    """Prévia do planejamento: segmentos, distribuição, consumo estimado e limite diário. Não consome a Brave."""
    _, _, summary = _segment_plan(db, auth, settings, body.segments, body.strategy, body.max_queries, body.max_products)
    return summary


@router.post("/searches", dependencies=WRITE, status_code=202)
def create_search(body: SearchInput, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    require_management(auth.user)
    if body.max_products > settings.radar_max_products: raise HTTPException(422, f"Limite de {settings.radar_max_products} produtos por pesquisa.")
    if body.mode == "auto":
        status = provider_status(settings)
        if not status["configured"]: raise HTTPException(409, status["message"])
        if service.queries_used_today(db) >= settings.radar_brave_daily_query_limit:
            raise HTTPException(429, f"Limite diário de {settings.radar_brave_daily_query_limit} consultas ao buscador atingido.")
        value, plan, summary = _segment_plan(db, auth, settings, body.segments, body.strategy, body.max_queries,
                                             body.max_products)
        if not body.plan_id: raise HTTPException(422, "Revise e confirme o planejamento antes de iniciar a pesquisa.")
        if body.plan_id != plan["plan_id"]:
            raise HTTPException(409, "O planejamento mudou desde a prévia (rodízio ou limite diário). Revise e confirme novamente.")
        if not plan["total"]: raise HTTPException(429, "Não há consultas disponíveis hoje para esta seleção.")
        if plan["uncovered"] and not body.confirm_uncovered:
            raise HTTPException(422, "Alguns segmentos ficariam sem consulta. Ajuste a seleção ou confirme o planejamento.")
        labels = {x["key"]: x["label"] for x in plan["segments"]}
        criteria = {"region": body.region or "Brasil", "segments": sorted(labels), "segment_labels": labels,
                    "use_ai": False, "strategy": body.strategy, "max_queries": plan["budget"],
                    "plan": {"plan_id": plan["plan_id"], "budget": plan["budget"], "total": plan["total"],
                             "queries": plan["queries"], "uncovered": plan["uncovered"],
                             "distribution": [{"key": x["key"], "label": x["label"], "queries": x["queries"],
                                               "equivalence": x["equivalence"], "discovery": x["discovery"],
                                               "fallback": x["fallback"]} for x in plan["segments"]]}}
        if body.use_ai: criteria["ai_notice"] = "IA não utilizada: a descoberta automática é determinística nesta versão."
        search, created = service.create_auto_search(db, auth.user, criteria, body.max_products,
                                                     before_commit=lambda: radar_profile.apply_plan(value, plan))
        return {**service.serialize_search(search), "created": created}
    criteria = body.model_dump(mode="json", exclude={"max_products", "source_ids"})
    if body.automatic_catalog:
        from app.services.refined_catalog_database import database_manifest
        manifest = database_manifest(db, auth.user.organization_id)
        criteria["catalog_terms"] = [value.get("label", key) for key, value in (manifest or {}).get("families", {}).items()
                                     if key != "unknown"][:30]
    if body.use_ai and not (settings.radar_ai_enabled and settings.radar_ai_model):
        criteria["use_ai"] = False; criteria["ai_notice"] = "IA indisponível; pesquisa seguirá em modo determinístico."
    max_products = body.max_products
    if body.full_catalog:
        if not body.source_ids: raise HTTPException(422, "Escolha o(s) fabricante(s) para a coleta do catálogo completo.")
        chosen = list(db.scalars(select(RadarSource).where(RadarSource.organization_id == auth.user.organization_id,
                                                           RadarSource.id.in_(body.source_ids))))
        if len(chosen) != len(set(body.source_ids)) or not all((x.config or {}).get("catalog_adapter") for x in chosen):
            raise HTTPException(422, "A coleta do catálogo completo só vale para fabricantes com adaptador de catálogo.")
        max_products = settings.radar_catalog_max_products
        criteria.update(full_catalog=True, segment="", category="", keyword="", brand="", automatic_catalog=False)
        criteria.pop("catalog_terms", None)
    try: value, created = service.create_search(db, auth.user, criteria, body.source_ids, max_products)
    except ValueError as exc: error(exc, 422)
    return {**service.serialize_search(value), "created": created}


@router.get("/searches")
def searches(db: DbSession, auth: CurrentAuth, limit: int = Query(20, ge=1, le=100)):
    values = db.scalars(select(RadarSearch).where(RadarSearch.organization_id == auth.user.organization_id)
                        .order_by(RadarSearch.created_at.desc()).limit(limit)).all()
    return {"items": [service.serialize_search(x) for x in values]}


@router.get("/searches/{identifier}")
def search_detail(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    try: value = service.search_scope(db, auth.user.organization_id, identifier)
    except LookupError as exc: error(exc)
    evidence_products = select(RadarEvidence.product_id).where(
        RadarEvidence.organization_id == auth.user.organization_id,
        RadarEvidence.search_id == identifier,
    )
    products = db.scalars(select(RadarProduct).where(
        RadarProduct.organization_id == auth.user.organization_id,
        RadarProduct.id.in_(evidence_products),
    ).order_by(RadarProduct.last_seen_at.desc())).all()
    return {**service.serialize_search(value), "products": [service.serialize_product(p) for p in products]}


@router.post("/searches/{identifier}/cancel", dependencies=WRITE)
def cancel(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    require_management(auth.user)
    try: value = service.search_scope(db, auth.user.organization_id, identifier)
    except LookupError as exc: error(exc)
    if value.status not in {"queued", "running"}: raise HTTPException(409, "A pesquisa já foi finalizada.")
    value.cancel_requested = True
    if value.status == "queued": value.status, value.finished_at = "cancelled", service.now()
    db.commit(); db.refresh(value); return service.serialize_search(value)


ORDERS = {
    "relevance": (RadarProduct.relevance_score.desc().nulls_last(), RadarProduct.last_seen_at.desc()),
    "recent": (RadarProduct.last_seen_at.desc(),),
    "novelty": (RadarProduct.novelty_kind.asc().nulls_last(), RadarProduct.relevance_score.desc().nulls_last()),
    "category": (RadarProduct.segment_key.asc().nulls_last(), RadarProduct.relevance_score.desc().nulls_last()),
    "sources": (RadarProduct.source_count.desc().nulls_last(), RadarProduct.relevance_score.desc().nulls_last()),
}


def product_query(db, auth, q="", comparison_status="", opportunity_status="", priority="", search_id=None,
                  novelty_kind="", segment="", equivalence=""):
    query = select(RadarProduct).where(RadarProduct.organization_id == auth.user.organization_id)
    if equivalence: query = query.where(RadarProduct.equivalence_level == equivalence)
    if comparison_status: query = query.where(RadarProduct.comparison_status == comparison_status)
    if novelty_kind: query = query.where(RadarProduct.novelty_kind == novelty_kind)
    if segment: query = query.where(RadarProduct.segment_key == segment)
    if search_id:
        evidence_products = select(RadarEvidence.product_id).where(
            RadarEvidence.organization_id == auth.user.organization_id,
            RadarEvidence.search_id == search_id,
        )
        query = query.where(RadarProduct.id.in_(evidence_products))
    if opportunity_status or priority:
        query = query.join(RadarOpportunity, RadarOpportunity.product_id == RadarProduct.id).where(
            RadarOpportunity.organization_id == auth.user.organization_id)
        if opportunity_status: query = query.where(RadarOpportunity.status == opportunity_status)
        if priority: query = query.where(RadarOpportunity.priority == priority)
    if q:
        term = f"%{q[:120]}%"
        query = query.where(or_(RadarProduct.title.ilike(term), RadarProduct.brand.ilike(term),
                                RadarProduct.model.ilike(term), RadarProduct.part_number.ilike(term)))
    return query


@router.get("/products")
def products(db: DbSession, auth: CurrentAuth, q: str = "", comparison_status: str = "", opportunity_status: str = "",
             priority: str = "", search_id: uuid.UUID | None = None, page: int = Query(1, ge=1, le=10000), page_size: int = Query(24, ge=1, le=100),
             novelty_kind: str = Query("", max_length=30), segment: str = Query("", max_length=120),
             order: Literal["relevance", "recent", "novelty", "category", "sources"] = "recent",
             equivalence: Literal["", "confirmed", "possible", "incompatible"] = ""):
    _selected_search(db, auth, search_id)
    query = product_query(db, auth, q, comparison_status, opportunity_status, priority, search_id, novelty_kind, segment,
                          equivalence)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    values = db.scalars(query.order_by(*ORDERS[order]).limit(page_size).offset((page - 1) * page_size)).all()
    ids = [x.id for x in values]
    opportunities = {x.product_id: x for x in db.scalars(select(RadarOpportunity).where(
        RadarOpportunity.organization_id == auth.user.organization_id, RadarOpportunity.product_id.in_(ids)))} if ids else {}
    matches = {x.product_id: x for x in db.scalars(select(RadarMatch).where(
        RadarMatch.organization_id == auth.user.organization_id, RadarMatch.product_id.in_(ids)))} if ids else {}
    # Com search_id: situação e fontes NAQUELA pesquisa; sem: na pesquisa mais recente que encontrou o produto.
    states = service.discovery_states(db, auth.user.organization_id, ids, search_id)
    sources = service.search_evidence(db, auth.user.organization_id, search_id, ids)
    return {"items": [{**service.serialize_product(x, opportunities.get(x.id), matches.get(x.id), states.get(x.id)),
                       "search_evidence": sources.get(x.id, [])} for x in values],
            "total": total, "page": page, "pages": max(1, (total + page_size - 1) // page_size)}


@router.get("/products/{identifier}")
def product_detail(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth, search_id: uuid.UUID | None = None):
    try: value = service.product_scope(db, auth.user.organization_id, identifier)
    except LookupError as exc: error(exc)
    opportunity = db.scalar(select(RadarOpportunity).where(RadarOpportunity.organization_id == auth.user.organization_id,
                                                            RadarOpportunity.product_id == identifier))
    match = db.scalar(select(RadarMatch).where(RadarMatch.organization_id == auth.user.organization_id,
                                               RadarMatch.product_id == identifier))
    evidence = db.scalars(select(RadarEvidence).where(RadarEvidence.organization_id == auth.user.organization_id,
        RadarEvidence.product_id == identifier).order_by(RadarEvidence.last_seen_at.desc())).all()
    history = db.scalars(select(RadarHistory).where(RadarHistory.organization_id == auth.user.organization_id,
        RadarHistory.product_id == identifier).order_by(RadarHistory.created_at.desc())).all()
    searches = {x.id: x for x in db.scalars(select(RadarSearch).where(
        RadarSearch.organization_id == auth.user.organization_id,
        RadarSearch.id.in_({e.search_id for e in evidence})))} if evidence else {}
    _selected_search(db, auth, search_id)
    discovery = service.discovery_states(db, auth.user.organization_id, [value.id], search_id).get(value.id)
    return {**service.serialize_product(value, opportunity, match, discovery), "evidence": [{"url": x.url,
        "source_company": x.source_company, "last_seen_at": x.last_seen_at, "first_seen_at": x.first_seen_at,
        "search_id": str(x.search_id), "in_selected_search": bool(search_id and x.search_id == search_id),
        "search_mode": (searches.get(x.search_id).criteria or {}).get("mode", "sites")
        if searches.get(x.search_id) else "", "query": ((x.payload or {}).get("discovery") or {}).get("query", ""),
        "segment": ((x.payload or {}).get("discovery") or {}).get("segment", ""),
        "query_kind": ((x.payload or {}).get("discovery") or {}).get("query_kind", "")} for x in evidence],
        "history": [{"event": x.event, "data": x.data, "actor_id": str(x.actor_id) if x.actor_id else None,
                     "created_at": x.created_at} for x in history]}


@router.put("/products/{identifier}/opportunity", dependencies=WRITE)
def opportunity(identifier: uuid.UUID, body: OpportunityInput, db: DbSession, auth: CurrentAuth):
    try: product = service.product_scope(db, auth.user.organization_id, identifier)
    except LookupError as exc: error(exc)
    try: value = service.save_opportunity(db, auth.user, product, **body.model_dump())
    except ValueError as exc: error(exc, 422)
    return service.serialize_opportunity(value)


NEW_BRAND_KINDS = ("equivalent_other_brand", "possible_equiv_other_brand")


def _our_items(db, organization_id, item_ids):
    """Itens do NOSSO catálogo publicado citados nas comparações (somente leitura; nunca de concorrentes)."""
    scope = compare_scope(db, organization_id)
    ids = []
    for value in item_ids:
        try: ids.append(uuid.UUID(str(value)))
        except (TypeError, ValueError): continue
    if not scope or not scope[1] or not ids: return {}
    rows = db.execute(select(RefinedCatalogItem.item_id, RefinedCatalogItem.payload).where(
        RefinedCatalogItem.run_id == scope[0], RefinedCatalogItem.source_id.in_(scope[1]), RefinedCatalogItem.item_id.in_(ids)))
    from app.services.refined_catalog_database import database_manifest, source_registry
    names = {key: value.get("name") for key, value in source_registry(database_manifest(db, organization_id) or {}).items()}
    out = {}
    for item_id, payload in rows:
        family = {"family_label": family_labels().get(item_family(payload), "")}
        out[str(item_id)] = {"item_id": str(item_id), "name": payload.get("title_original") or payload.get("title_search") or "",
                             "sku": payload.get("sku") or payload.get("record_key") or "", "source_id": payload.get("source_id"),
                             "source_name": payload.get("source_name") or names.get(payload.get("source_id")) or payload.get("source_id") or "",
                             "brand": payload.get("brand_claimed") or "", "category": (payload.get("category_original") or "")[:160],
                             "family": family.get("family_label") or ""}
    return out


@router.get("/equivalents")
def equivalents(db: DbSession, auth: CurrentAuth, level: Literal["", "confirmed", "possible", "incompatible"] = "",
                new_brand: bool = False, q: str = Query("", max_length=120), page: int = Query(1, ge=1, le=10000),
                page_size: int = Query(24, ge=1, le=100), search_id: uuid.UUID | None = None):
    """Produtos equivalentes encontrados: o produto descoberto ao lado do item nosso, com a comparação dos atributos.
    Padrão: equivalências confirmadas e possíveis (estas sinalizadas para validação)."""
    org = auth.user.organization_id
    _selected_search(db, auth, search_id)
    base = product_query(db, auth, q, search_id=search_id).where(RadarProduct.equivalence_level.is_not(None))
    if new_brand: base = base.where(RadarProduct.novelty_kind.in_(NEW_BRAND_KINDS))
    counts = {name: db.scalar(select(func.count()).select_from(
        base.where(RadarProduct.equivalence_level == name).subquery())) or 0 for name in ("confirmed", "possible", "incompatible")}
    query = base.where(RadarProduct.equivalence_level.in_([level] if level else ["confirmed", "possible"]))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rank = case((RadarProduct.equivalence_level == "confirmed", 0), (RadarProduct.equivalence_level == "possible", 1), else_=2)
    values = db.scalars(query.order_by(rank, RadarProduct.relevance_score.desc().nulls_last(), RadarProduct.last_seen_at.desc())
                        .limit(page_size).offset((page - 1) * page_size)).all()
    ids = [x.id for x in values]
    matches = {x.product_id: x for x in db.scalars(select(RadarMatch).where(
        RadarMatch.organization_id == org, RadarMatch.product_id.in_(ids)))} if ids else {}
    opportunities = {x.product_id: x for x in db.scalars(select(RadarOpportunity).where(
        RadarOpportunity.organization_id == org, RadarOpportunity.product_id.in_(ids)))} if ids else {}
    pairs = {}
    for value in values:
        related = (matches[value.id].related or []) if value.id in matches else []
        pairs[value.id] = next((r for r in related if r.get("level") != "identity"), None)
    ours = _our_items(db, org, [p.get("item_id") for p in pairs.values() if p])
    states = service.discovery_states(db, org, ids, search_id)
    sources = service.search_evidence(db, org, search_id, ids)
    items = []
    for value in values:
        pair = pairs.get(value.id) or {}
        fallback = {"item_id": pair.get("item_id"), "name": pair.get("name", ""), "source_id": pair.get("source_id")} if pair else None
        items.append({"product": service.serialize_product(value, opportunities.get(value.id), matches.get(value.id),
                                                           states.get(value.id)),
                      "ours": ours.get(str(pair.get("item_id"))) or fallback, "comparison": pair or None,
                      "brand_not_sold": value.novelty_kind in NEW_BRAND_KINDS, "search_evidence": sources.get(value.id, [])})
    return {"items": items, "total": total, "page": page, "pages": max(1, (total + page_size - 1) // page_size),
            "counts": counts, "labels": EQUIVALENCE_LABELS}


def _export_rows(db, auth, filters):
    """Mesmos filtros da tela (inclusive a pesquisa selecionada); sem filtro, a visão acumulada."""
    _selected_search(db, auth, filters.get("search_id"))
    order = filters.pop("_order", None) or "recent"
    values = db.scalars(product_query(db, auth, **filters).order_by(*ORDERS[order])).all()
    org, search_id, ids = auth.user.organization_id, filters.get("search_id"), [x.id for x in values]
    states = service.discovery_states(db, org, ids, search_id)
    sources = service.search_evidence(db, org, search_id, ids)       # com pesquisa: a empresa/URL DAQUELA execução
    rows = []
    for x in values:
        found = (sources.get(x.id) or [{}])[0]
        rows.append([x.title, x.brand, x.manufacturer, x.model, x.part_number, x.category, found.get("source_company") or x.source_company,
                     found.get("url") or x.source_url, str(x.price or ""), x.currency, x.comparison_status, x.comparison_justification,
                     NOVELTY_LABELS.get(x.novelty_kind or "", ""), "" if x.relevance_score is None else str(x.relevance_score),
                     x.source_count or "", x.segment_key or "", EQUIVALENCE_LABELS.get(x.equivalence_level or "", ""),
                     (states.get(x.id) or {}).get("label", "")])
    return rows


HEADERS = ["Produto", "Marca", "Fabricante", "Modelo", "Código fabricante", "Categoria", "Empresa brasileira",
           "URL original", "Preço", "Moeda", "Situação PRM", "Justificativa", "Tipo de oportunidade", "Relevância",
           "Fontes comerciais identificadas", "Segmento", "Equivalência com nosso catálogo", "Situação na pesquisa"]


def safe_cell(value):
    return _safe_csv_cell(str(value or ""))


def export_filters(q: str = Query("", max_length=120), comparison_status: str = Query("", max_length=30),
                   opportunity_status: str = Query("", max_length=30), priority: str = Query("", max_length=30),
                   search_id: uuid.UUID | None = None, novelty_kind: str = Query("", max_length=30),
                   segment: str = Query("", max_length=120), equivalence: Literal["", "confirmed", "possible", "incompatible"] = "",
                   order: Literal["relevance", "recent", "novelty", "category", "sources"] = "recent"):
    return {"q": q, "comparison_status": comparison_status, "opportunity_status": opportunity_status, "priority": priority,
            "search_id": search_id, "novelty_kind": novelty_kind, "segment": segment, "equivalence": equivalence, "_order": order}


ExportFilters = Annotated[dict, Depends(export_filters)]


def _export_name(filters, extension):
    return f"radar-produtos-pesquisa-{str(filters['search_id'])[:8]}.{extension}" if filters.get("search_id") else f"radar-produtos.{extension}"


@router.get("/export.csv")
def export_csv(db: DbSession, auth: CurrentAuth, filters: ExportFilters):
    stream = io.StringIO(); writer = csv.writer(stream, delimiter=";"); writer.writerow(HEADERS)
    writer.writerows([[safe_cell(v) for v in row] for row in _export_rows(db, auth, dict(filters))])
    return Response("\ufeff" + stream.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={_export_name(filters, 'csv')}"})


@router.get("/export.xlsx")
def export_xlsx(db: DbSession, auth: CurrentAuth, filters: ExportFilters):
    book = Workbook(); sheet = book.active; sheet.title = "Radar de Produtos"; sheet.append(HEADERS)
    for row in _export_rows(db, auth, dict(filters)): sheet.append([safe_cell(v) for v in row])
    output = io.BytesIO(); book.save(output); book.close(); output.seek(0)
    return StreamingResponse(output, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={_export_name(filters, 'xlsx')}"})
