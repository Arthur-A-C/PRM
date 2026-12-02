"""Product Radar orchestration, persistence, tenant scoping and opportunity audit."""
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.models.identity import User
from app.services.access import MANAGERS
from app.models.product_radar import (RadarEvidence, RadarHistory, RadarMatch, RadarOpportunity,
                                      RadarProduct, RadarSearch, RadarSource)
from app.services.radar_compare import catalog_candidates, classify
from app.services.radar_equivalence import EQUIVALENCE_LABELS
from app.services.radar_discovery import ConfiguredSiteProvider
from app.services.radar_extract import brands_conflict, canonical_key, canonical_url, legacy_canonical_key, product_brand
from app.services.radar_profile import (active_segments, generate_queries, get_profile, match_segment, refresh_profile,
                                        segment_fit)
from app.services.radar_rank import NOVELTY_LABELS, novelty_kind, relevance
from app.services.radar_search import SearchError, group_candidates, is_brazilian, provider_for
from app.services.supplier_web import site_host

STATUSES = ("new", "analyzing", "interesting", "quotation", "approved", "discarded")
PRIORITIES = ("low", "normal", "high", "urgent")
ORPHAN_MARGIN_SECONDS = 10 * 60     # folga além de radar_max_search_seconds antes de considerar a pesquisa abandonada
GENERIC_FAILURE = "A pesquisa falhou por um erro interno. Tente novamente; se persistir, avise o administrador."
ORPHAN_FAILURE = "A pesquisa foi interrompida porque o processamento parou inesperadamente. Inicie uma nova pesquisa."

log = logging.getLogger(__name__)


def now(): return datetime.now(timezone.utc)


def search_hash(criteria, source_ids):
    document = {"criteria": criteria, "sources": sorted(str(x) for x in source_ids)}
    return hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def source_scope(db, organization_id, identifier):
    source = db.scalar(select(RadarSource).where(RadarSource.id == identifier, RadarSource.organization_id == organization_id))
    if not source: raise LookupError("Fonte não encontrada nesta organização.")
    return source


def search_scope(db, organization_id, identifier):
    search = db.scalar(select(RadarSearch).where(RadarSearch.id == identifier, RadarSearch.organization_id == organization_id))
    if not search: raise LookupError("Pesquisa não encontrada nesta organização.")
    return search


def product_scope(db, organization_id, identifier):
    product = db.scalar(select(RadarProduct).where(RadarProduct.id == identifier, RadarProduct.organization_id == organization_id))
    if not product: raise LookupError("Produto não encontrado nesta organização.")
    return product


def serialize_source(value):
    return {"id": str(value.id), "name": value.name, "base_url": value.base_url, "source_type": value.source_type,
            "region": value.region, "active": value.active, "rate_limit_seconds": value.rate_limit_seconds,
            "config": value.config or {}, "last_checked_at": value.last_checked_at}


def serialize_search(value):
    return {"id": str(value.id), "status": value.status, "criteria": value.criteria or {}, "max_products": value.max_products,
            "metrics": value.metrics or {}, "error": value.error, "cancel_requested": value.cancel_requested,
            "created_at": value.created_at, "started_at": value.started_at, "finished_at": value.finished_at}


DISCOVERY_LABELS = {"new": "Novo nesta pesquisa", "known": "Já conhecido", "new_source": "Nova fonte encontrada"}


def discovery_states(db, organization_id, product_ids, search_id=None):
    """Situação de cada produto numa pesquisa, derivada das evidências (nada é regravado; vale para dados antigos).

    - "new": a pesquisa é a primeira em que o produto apareceu;
    - "new_source": já conhecido, mas a pesquisa o encontrou em um fornecedor (site) que ainda não o tinha mostrado;
    - "known": já conhecido e só nos fornecedores de antes.
    Sem ``search_id``, vale a pesquisa mais recente que encontrou o produto."""
    ids = list(product_ids)
    if not ids: return {}
    rows = db.execute(select(RadarEvidence.product_id, RadarEvidence.search_id, RadarEvidence.source_id,
                             RadarEvidence.source_company, RadarEvidence.first_seen_at, RadarEvidence.payload)
                      .where(RadarEvidence.organization_id == organization_id, RadarEvidence.product_id.in_(ids))).all()
    by_product = {}
    for product_id, sid, source_id, company, first_seen, payload in rows:
        slot = by_product.setdefault(product_id, {}).setdefault(sid, {"at": first_seen, "sources": {}, "scope": "in"})
        slot["at"] = min(slot["at"], first_seen)
        slot["sources"][source_id] = company or ""
        if ((payload or {}).get("discovery") or {}).get("scope") == "ambiguous": slot["scope"] = "ambiguous"
    out = {}
    for product_id, searches in by_product.items():
        ordered = sorted(searches.items(), key=lambda kv: kv[1]["at"])
        target = next((i for i, (sid, _) in enumerate(ordered) if sid == search_id), None) if search_id else len(ordered) - 1
        if target is None: continue
        sid, slot = ordered[target]
        earlier = {s for _, other in ordered[:target] for s in other["sources"]}
        added = [name for source, name in slot["sources"].items() if source not in earlier]
        state = "new" if target == 0 else "new_source" if added else "known"
        out[product_id] = {"state": state, "label": DISCOVERY_LABELS[state], "search_id": str(sid), "seen_at": slot["at"],
                           "new_sources": added if state == "new_source" else [], "searches": len(ordered),
                           "scope": slot["scope"]}
    return out


def serialize_product(value, opportunity=None, match=None, discovery=None):
    price = float(value.price) if value.price is not None else None
    return {"id": str(value.id), "title": value.title, "brand": value.brand, "manufacturer": value.manufacturer,
            "model": value.model, "part_number": value.part_number, "category": value.category,
            "description": value.description, "image_url": value.image_url, "source_company": value.source_company,
            "source_url": value.source_url, "price": price, "currency": value.currency,
            "specifications": value.specifications or {}, "comparison_status": value.comparison_status,
            "comparison_confidence": float(value.comparison_confidence or 0),
            "comparison_justification": value.comparison_justification,
            "first_seen_at": value.first_seen_at, "last_seen_at": value.last_seen_at,
            "related": (match.related if match else []), "opportunity": serialize_opportunity(opportunity) if opportunity else None,
            "segment_key": value.segment_key, "novelty_kind": value.novelty_kind,
            "novelty_label": NOVELTY_LABELS.get(value.novelty_kind or "", ""), "source_count": value.source_count,
            "relevance_score": float(value.relevance_score) if value.relevance_score is not None else None,
            "relevance_reasons": value.relevance_reasons or [], "equivalence_level": value.equivalence_level,
            "equivalence_label": EQUIVALENCE_LABELS.get(value.equivalence_level or "", ""),
            "discovery_state": (discovery or {}).get("state"), "discovery_label": (discovery or {}).get("label", ""),
            "discovery_new_sources": (discovery or {}).get("new_sources", []),
            "discovery_seen_at": (discovery or {}).get("seen_at"), "discovery_searches": (discovery or {}).get("searches", 0),
            "segment_scope": (discovery or {}).get("scope", "in")}


def serialize_opportunity(value):
    return {"id": str(value.id), "product_id": str(value.product_id), "status": value.status, "priority": value.priority,
            "responsible_user_id": str(value.responsible_user_id) if value.responsible_user_id else None,
            "notes": value.notes, "created_at": value.created_at, "updated_at": value.updated_at}


def create_search(db, user, criteria, source_ids, max_products):
    sources = list(db.scalars(select(RadarSource).where(RadarSource.organization_id == user.organization_id,
        RadarSource.active.is_(True), RadarSource.id.in_(source_ids)))) if source_ids else list(db.scalars(
        select(RadarSource).where(RadarSource.organization_id == user.organization_id, RadarSource.active.is_(True),
                                  RadarSource.source_type != "discovered")))
    if not source_ids:          # catálogo completo de fabricante só roda quando escolhido explicitamente
        sources = [s for s in sources if not (s.config or {}).get("catalog_adapter")]
    if not sources: raise ValueError("Cadastre e ative ao menos uma fonte pública para iniciar a pesquisa.")
    if source_ids and {s.id for s in sources} != set(source_ids): raise ValueError("Uma fonte não pertence à organização ou está inativa.")
    digest = search_hash(criteria, [s.id for s in sources])
    active = db.scalar(select(RadarSearch).where(RadarSearch.organization_id == user.organization_id,
        RadarSearch.query_hash == digest, RadarSearch.status.in_(("queued", "running"))))
    if active: return active, False
    search = RadarSearch(organization_id=user.organization_id, created_by_id=user.id, query_hash=digest,
        status="queued", criteria={**criteria, "source_ids": [str(s.id) for s in sources]}, max_products=max_products,
        metrics={"pages": 0, "extracted": 0, "discarded": 0, "errors": 0, "sources": len(sources), "limitations": []})
    db.add(search)
    try:
        db.commit(); db.refresh(search)
    except IntegrityError:
        db.rollback()
        active = db.scalar(select(RadarSearch).where(RadarSearch.organization_id == user.organization_id,
            RadarSearch.query_hash == digest, RadarSearch.status.in_(("queued", "running"))))
        if active: return active, False
        raise
    return search, True


def _cancelled(db, search):
    db.refresh(search, attribute_names=["cancel_requested"])
    return bool(search.cancel_requested)


def _merge_product(db, target, duplicate):
    """Merge an older URL identity into the current canonical product without losing audit data."""
    for evidence in list(db.scalars(select(RadarEvidence).where(RadarEvidence.product_id == duplicate.id))):
        exists = db.scalar(select(RadarEvidence.id).where(
            RadarEvidence.organization_id == evidence.organization_id,
            RadarEvidence.product_id == target.id,
            RadarEvidence.url == evidence.url,
            RadarEvidence.search_id == evidence.search_id,
        ))
        if exists:
            db.delete(evidence)
        else:
            evidence.product_id = target.id
    duplicate_match = db.scalar(select(RadarMatch).where(RadarMatch.product_id == duplicate.id))
    if duplicate_match:
        db.delete(duplicate_match)
    target_opportunity = db.scalar(select(RadarOpportunity).where(RadarOpportunity.product_id == target.id))
    duplicate_opportunity = db.scalar(select(RadarOpportunity).where(RadarOpportunity.product_id == duplicate.id))
    if duplicate_opportunity and target_opportunity:
        for history in db.scalars(select(RadarHistory).where(RadarHistory.opportunity_id == duplicate_opportunity.id)):
            history.opportunity_id = target_opportunity.id
        db.delete(duplicate_opportunity)
    elif duplicate_opportunity:
        duplicate_opportunity.product_id = target.id
    for history in db.scalars(select(RadarHistory).where(RadarHistory.product_id == duplicate.id)):
        history.product_id = target.id
    db.flush()
    db.delete(duplicate)
    db.flush()


def _paused_until(source):
    """Cooldown requested by the site itself (HTTP 429/503 + Retry-After) in an earlier run."""
    try:
        value = datetime.fromisoformat((source.config or {}).get("paused_until") or "")
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


PHASES = (("catalog", "Analisando catálogo"), ("queries", "Gerando pesquisas"), ("searching", "Buscando sites brasileiros"),
          ("extracting", "Extraindo produtos"), ("comparing", "Comparando com nossa base"),
          ("ranking", "Organizando oportunidades"), ("done", "Pesquisa concluída"))
ZONE = ZoneInfo("America/Sao_Paulo")


def queries_used_today(db, at=None):
    """Consultas pagas ao buscador desde a meia-noite (Brasília), somando todas as organizações (chave única)."""
    at = at or now()
    midnight = at.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.scalars(select(RadarSearch.metrics).where(RadarSearch.created_at >= midnight))
    return sum(int((m or {}).get("queries") or 0) for m in rows)


def queries_reserved(db, at=None):
    """Consultas planejadas por pesquisas automáticas na fila/em execução e ainda não feitas (todas as organizações)."""
    at = at or now()
    midnight = at.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.execute(select(RadarSearch.criteria, RadarSearch.metrics).where(
        RadarSearch.created_at >= midnight, RadarSearch.status.in_(("queued", "running")))).all()
    total = 0
    for criteria, metrics in rows:
        planned = len(((criteria or {}).get("plan") or {}).get("queries") or [])
        total += max(0, planned - int((metrics or {}).get("queries") or 0))
    return total


def fail_orphaned(db, settings, at=None):
    """Pesquisas "running" além do tempo máximo + folga ficaram órfãs (worker morreu): marca como falha.

    Assim a deduplicação deixa de devolvê-las e a reserva de consultas do buscador é liberada (``queries_reserved``
    só conta queued/running; ``queries_used_today`` continua contando apenas as consultas de fato feitas).
    Seguro com um único worker: ele só reivindica entre pesquisas, então nada legítimo está em execução tão antigo."""
    limit = (at or now()) - timedelta(seconds=settings.radar_max_search_seconds + ORPHAN_MARGIN_SECONDS)
    stale = list(db.scalars(select(RadarSearch).where(
        RadarSearch.status == "running",
        func.coalesce(RadarSearch.started_at, RadarSearch.created_at) < limit).with_for_update(skip_locked=True)))
    for search in stale:
        log.warning("Pesquisa do Radar %s órfã (running desde %s); marcada como falha.", search.id, search.started_at)
        search.status, search.error, search.finished_at = "failed", ORPHAN_FAILURE, now()
    if stale: db.commit()
    return len(stale)


def create_auto_search(db, user, criteria, max_products, before_commit=None):
    """Pesquisa automática: não exige fonte cadastrada; o perfil do catálogo gera as consultas no worker.
    ``before_commit`` roda só quando a pesquisa é de fato criada (ex.: confirmar o rodízio do plano)."""
    criteria = {**criteria, "mode": "auto"}
    digest = search_hash(criteria, [])
    active = db.scalar(select(RadarSearch).where(RadarSearch.organization_id == user.organization_id,
        RadarSearch.query_hash == digest, RadarSearch.status.in_(("queued", "running"))))
    if active: return active, False
    search = RadarSearch(organization_id=user.organization_id, created_by_id=user.id, query_hash=digest, status="queued",
        criteria={**criteria, "source_ids": []}, max_products=max_products,
        metrics={"phase": "queued", "pages": 0, "extracted": 0, "discarded": 0, "errors": 0, "queries": 0,
                 "sites_found": 0, "limitations": []})
    if before_commit: before_commit()
    db.add(search); db.commit(); db.refresh(search)
    return search, True


def _phase(db, search, metrics, phase):
    metrics["phase"] = phase
    search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit()


def _persist_observed(db, search, source, observed, touched, *, discovery=None):
    """Grava/atualiza o produto observado, compara com o catálogo e registra a evidência. Reutilizado por todos os modos."""
    key, timestamp = canonical_key(observed), now()
    keys = list(dict.fromkeys((key, legacy_canonical_key(observed))))
    found = {p.canonical_key: p for p in db.scalars(select(RadarProduct).where(
        RadarProduct.organization_id == search.organization_id, RadarProduct.canonical_key.in_(keys)))}
    if found.get(key) is not None and brands_conflict(found[key].brand or found[key].manufacturer, product_brand(observed)):
        # Mesmo código em duas marcas explícitas diferentes: produtos distintos (identidade marca + código).
        key = canonical_key(observed, brand_scoped=True)
        found = {p.canonical_key: p for p in db.scalars(select(RadarProduct).where(
            RadarProduct.organization_id == search.organization_id, RadarProduct.canonical_key == key))}
    product = found.get(key)
    for old_key in keys[1:]:          # produto gravado com a chave anterior: passa a usar a chave atual, sem perder nada
        legacy = found.get(old_key)
        if legacy is None or legacy is product: continue
        if product is None:
            product, legacy.canonical_key = legacy, key
        else:
            _merge_product(db, product, legacy); touched.pop(legacy.id, None)
    # Catálogo de fabricante: a identidade é o código/modelo publicado; a URL pode ter vários modelos (tabela, versões).
    url_products = [] if (observed.get("shared_page") or observed.get("catalog")) else list(db.scalars(select(RadarProduct).where(
        RadarProduct.organization_id == search.organization_id,
        RadarProduct.source_url == observed["source_url"],
    ).order_by(RadarProduct.created_at.desc())))
    if not product and url_products:
        product = url_products.pop(0)
        product.canonical_key = key
    for url_product in url_products:
        if url_product.id != product.id:
            _merge_product(db, product, url_product)
            touched.pop(url_product.id, None)
    if not product:
        product = RadarProduct(organization_id=search.organization_id, canonical_key=key,
            first_seen_at=timestamp, last_seen_at=timestamp, source_url=observed["source_url"], title=observed["title"])
        db.add(product); db.flush()
    for field in ("title", "brand", "manufacturer", "model", "part_number", "category", "description",
                  "image_url", "source_company", "source_url", "price", "currency", "specifications"):
        value = observed.get(field)
        if field == "image_url" and not value:
            if canonical_url(product.image_url) == canonical_url(product.source_url):
                product.image_url = ""
            continue
        if value not in (None, "", {}): setattr(product, field, value)
    product.last_seen_at = timestamp
    comparison = classify(observed, catalog_candidates(db, search.organization_id, observed))
    product.comparison_status, product.comparison_confidence = comparison["status"], comparison["score"]
    product.comparison_justification, product.equivalence_level = comparison["justification"], comparison["equivalence"]
    match = db.scalar(select(RadarMatch).where(RadarMatch.organization_id == search.organization_id,
        RadarMatch.product_id == product.id))
    if not match:
        match = RadarMatch(organization_id=search.organization_id, product_id=product.id,
                           match_type=comparison["status"], evaluated_at=timestamp)
        db.add(match)
    match.match_type, match.score, match.justification = comparison["status"], comparison["score"], comparison["justification"]
    match.related, match.evaluated_at = comparison["related"], timestamp
    evidence = db.scalar(select(RadarEvidence).where(RadarEvidence.organization_id == search.organization_id,
        RadarEvidence.product_id == product.id, RadarEvidence.search_id == search.id,
        RadarEvidence.url == observed["source_url"]))
    if not evidence:
        evidence = RadarEvidence(organization_id=search.organization_id, product_id=product.id, source_id=source.id,
            search_id=search.id, url=observed["source_url"], source_company=source.name, first_seen_at=timestamp,
            last_seen_at=timestamp)
        db.add(evidence)
    payload = {k: (str(v) if k == "price" and v is not None else v) for k, v in observed.items() if k not in {"description"}}
    if discovery: payload["discovery"] = discovery
    evidence.payload, evidence.last_seen_at = payload, timestamp
    touched[product.id] = {"segment": (discovery or {}).get("segment"), "related": len(comparison["related"])}
    return product


def _safe_profile(db, organization_id):
    """Perfil atualizado ou None; falha ao ler o catálogo não pode interromper a coleta (savepoint isolado)."""
    try:
        with db.begin_nested():
            return refresh_profile(db, organization_id)
    except Exception:
        return None


def _rank_touched(db, search, touched, profile, count_only=None):
    """Fontes distintas, segmento, tipo de novidade e relevância dos produtos observados nesta pesquisa.
    ``count_only``: ids que entram na contagem de novidades/equivalentes (ex.: só os novos nesta pesquisa)."""
    segments = {s["key"]: s for s in ((profile.data or {}).get("segments", []) if profile else [])}
    our_brands = (profile.data or {}).get("brands", []) if profile else []
    novelties, equivalents = 0, {}
    for product_id, info in touched.items():
        product = db.get(RadarProduct, product_id)
        if product is None: continue
        product.source_count = db.scalar(select(func.count(func.distinct(RadarEvidence.source_id))).where(
            RadarEvidence.organization_id == search.organization_id, RadarEvidence.product_id == product.id)) or 0
        observed = serialize_product(product)
        key, adherence, known = (match_segment(observed, profile, info.get("segment")) if profile else (None, 0, True))
        product.segment_key = key
        kind = novelty_kind(product.comparison_status, product.brand or product.manufacturer, our_brands, known,
                            product.equivalence_level)
        product.novelty_kind = kind
        product.relevance_score, product.relevance_reasons = relevance(
            observed, status=product.comparison_status, kind=kind, segment=segments.get(key), adherence=adherence,
            source_count=product.source_count, related_count=info.get("related", 0))
        if count_only is not None and product_id not in count_only: continue
        novelties += product.comparison_status == "potential_novelty" and product.equivalence_level not in ("confirmed", "possible")
        equivalents[product.equivalence_level or ""] = equivalents.get(product.equivalence_level or "", 0) + 1
    db.flush()
    search.equivalents = equivalents
    return novelties


def rerank_products(db, organization_id, limit=2000):
    """Recompara e reordena descobertas já gravadas com o catálogo/perfil atuais. Sem rede: nenhum site é reaberto."""
    profile = _safe_profile(db, organization_id)
    products = list(db.scalars(select(RadarProduct).where(RadarProduct.organization_id == organization_id)
                               .order_by(RadarProduct.last_seen_at.desc()).limit(limit)))
    touched = {}
    for product in products:
        observed = serialize_product(product)
        comparison = classify(observed, catalog_candidates(db, organization_id, observed))
        product.comparison_status, product.comparison_confidence = comparison["status"], comparison["score"]
        product.comparison_justification, product.equivalence_level = comparison["justification"], comparison["equivalence"]
        match = db.scalar(select(RadarMatch).where(RadarMatch.organization_id == organization_id,
                                                   RadarMatch.product_id == product.id))
        if match:
            match.match_type, match.score, match.justification = comparison["status"], comparison["score"], comparison["justification"]
            match.related, match.evaluated_at = comparison["related"], now()
        last = db.scalar(select(RadarEvidence.payload).where(RadarEvidence.organization_id == organization_id,
            RadarEvidence.product_id == product.id).order_by(RadarEvidence.last_seen_at.desc()).limit(1)) or {}
        touched[product.id] = {"segment": (last.get("discovery") or {}).get("segment"), "related": len(comparison["related"])}
    search = SimpleNamespace(organization_id=organization_id)
    novelties = _rank_touched(db, search, touched, profile) if touched else 0
    counts = getattr(search, "equivalents", {}) or {}
    return {"products": len(products), "novelties": novelties, "equivalents_confirmed": counts.get("confirmed", 0),
            "equivalents_possible": counts.get("possible", 0)}


def _live_progress(db, search, metrics, source, interval=5.0, consume=None):
    """Grava o andamento da coleta enquanto ela roda (a tela consulta a cada poucos segundos): página atual,
    páginas lidas, produtos achados e descartes até agora. No máximo uma gravação a cada ``interval`` segundos.
    ``consume`` grava no banco os produtos achados até aqui: numa coleta longa (site inteiro) nada se perde se o
    worker for reiniciado no meio, e os produtos já aparecem na tela durante a coleta."""
    last = [0.0]

    def report(result, url):
        if time.monotonic() - last[0] < interval and url: return
        last[0] = time.monotonic()
        if consume: consume(result)
        metrics["live"] = {"source": source.name, "url": url[:300], "pages": result.pages, "products": len(result.products),
                           "discarded": result.discarded, "errors": len(result.errors), "notes": list(result.notes)[-3:],
                           "at": now().isoformat()}
        search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit()
    return report


def _discover_source(db, search, source, crawl_target, remaining, provider_factory, metrics, deadline=None, consume=None):
    """Coleta páginas de UMA fonte (robots, Crawl-delay, 429, SSRF, limites ficam no provedor de coleta)."""
    paused_until = _paused_until(source)
    if paused_until and paused_until > now():
        metrics.setdefault("limitations", []).append(
            f"{source.name}: fonte em espera até {paused_until:%d/%m %H:%M} UTC porque o site pediu pausa.")
        return None
    provider = provider_factory()
    try: provider.progress = _live_progress(db, search, metrics, source, consume=consume)
    except AttributeError: pass  # provedores sem atributos livres (testes) seguem sem progresso ao vivo
    try:
        result = provider.discover(crawl_target, search.criteria if crawl_target is source else {}, remaining,
                                   cancelled=lambda: _cancelled(db, search), deadline=deadline)
    except Exception as exc:
        metrics.pop("live", None)
        metrics["errors"] = metrics.get("errors", 0) + 1
        metrics.setdefault("source_errors", []).append({"source": source.name, "error": str(exc)[:240]})
        return None
    metrics.pop("live", None)
    metrics["pages"] = metrics.get("pages", 0) + result.pages
    metrics["discarded"] = metrics.get("discarded", 0) + result.discarded
    for reason, info in (getattr(result, "reasons", None) or {}).items():
        entry = metrics.setdefault("discard_reasons", {}).setdefault(reason, {"count": 0, "examples": []})
        entry["count"] += info["count"]
        entry["examples"] = (entry["examples"] + info["examples"])[:3]
    metrics.setdefault("notes", []).extend(f"{source.name}: {note}" for note in (getattr(result, "notes", None) or []))
    metrics["errors"] = metrics.get("errors", 0) + len(result.errors)
    metrics.setdefault("limitations", []).extend(result.limitations)
    metrics.setdefault("source_errors", []).extend(result.errors[:20])
    if getattr(result, "catalog", None):
        metrics.setdefault("catalog", {})[source.name] = result.catalog
    source.last_checked_at = now()
    if getattr(result, "pause_seconds", None):
        source.config = {**(source.config or {}),
                         "paused_until": (now() + timedelta(seconds=result.pause_seconds)).isoformat()}
    return result


def _time_limit(metrics, settings, seconds=None):
    seconds = seconds or settings.radar_max_search_seconds
    metrics.setdefault("limitations", []).append(
        f"Tempo máximo da pesquisa ({seconds}s) atingido; resultados parciais.")


def _execute_sites(db, search, settings, metrics, provider_factory, touched):
    # Coleta do site inteiro (concorrente): prazo próprio, bem maior; pesquisas comuns seguem no limite curto.
    full = bool((search.criteria or {}).get("full_site"))
    seconds = settings.competitor_max_search_seconds if full else settings.radar_max_search_seconds
    deadline = time.monotonic() + seconds
    products_seen = 0
    source_ids = [uuid.UUID(x) for x in search.criteria.get("source_ids", [])]
    sources = list(db.scalars(select(RadarSource).where(RadarSource.organization_id == search.organization_id,
        RadarSource.id.in_(source_ids), RadarSource.active.is_(True)).order_by(RadarSource.name)))
    for source in sources:
        if _cancelled(db, search) or time.monotonic() > deadline: break
        remaining = search.max_products - products_seen
        if remaining <= 0: break
        done = [0]   # quantos produtos desta fonte já foram gravados (durante a coleta ou no fim)

        def consume(result, source=source, done=done):
            nonlocal products_seen
            for observed in result.products[done[0]:]:
                if products_seen >= search.max_products: break
                _persist_observed(db, search, source, observed, touched)
                products_seen += 1
            done[0] = len(result.products)
            metrics["extracted"] = products_seen

        result = _discover_source(db, search, source, source, remaining, provider_factory, metrics, deadline,
                                  consume=consume)
        if result is None:
            search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit(); continue
        consume(result)   # também ao cancelar: o que já foi encontrado fica gravado
        metrics["extracted"] = products_seen
        search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit()
    if time.monotonic() > deadline:
        _time_limit(metrics, settings, seconds)


def _discovered_source(db, search, batch, provider_code):
    source = db.scalar(select(RadarSource).where(RadarSource.organization_id == search.organization_id,
                                                 RadarSource.base_url == batch.base_url))
    if source is None:
        source = RadarSource(organization_id=search.organization_id, name=batch.host[:200], base_url=batch.base_url,
                             source_type="discovered", region="Brasil", active=True, rate_limit_seconds=2,
                             config={"provider": provider_code, "discovered_at": now().isoformat()})
        db.add(source); db.flush()
    elif source.source_type == "discovered":
        source.config = {**(source.config or {}), "last_seen_by_search": str(search.id)}
    return source


def _execute_auto(db, search, settings, metrics, provider_factory, search_provider, touched, profile):
    deadline = time.monotonic() + settings.radar_max_search_seconds
    criteria = search.criteria or {}
    if profile is None or not (profile.data or {}).get("segments"):
        metrics.setdefault("limitations", []).append(
            "Não há catálogo próprio publicado com segmentos suficientes para gerar pesquisas automáticas.")
        return
    metrics["catalog_items"] = profile.data.get("catalog_items", 0)
    metrics["segments"] = len(active_segments(profile, criteria.get("segments")))
    _phase(db, search, metrics, "queries")
    max_queries = settings.radar_brave_max_queries_per_search
    remaining_today = settings.radar_brave_daily_query_limit - (queries_used_today(db) - int(metrics.get("queries") or 0))
    if remaining_today <= 0:
        metrics.setdefault("limitations", []).append(
            f"Limite diário de {settings.radar_brave_daily_query_limit} consultas ao buscador atingido; tente amanhã.")
        return
    strategy = criteria.get("strategy") or "mixed"
    confirmed = (criteria.get("plan") or {}).get("queries")
    if confirmed:
        # Plano confirmado pelo usuário na prévia: só os segmentos escolhidos, na distribuição mostrada.
        limit = min(max_queries, remaining_today)
        planned = [dict(q) for q in confirmed][:limit]
        if len(confirmed) > limit:
            metrics.setdefault("limitations", []).append(
                f"Limite de consultas atingido: {len(confirmed) - limit} consulta(s) do plano não foram feitas.")
        metrics["segments"] = len(criteria.get("segments") or [])
    else:   # pesquisas criadas antes da seleção obrigatória de segmentos
        planned = generate_queries(profile, min(max_queries, remaining_today), criteria.get("segments"), strategy)
    metrics["queries_planned"] = len(planned)
    metrics["strategy"] = strategy
    metrics["equivalence_queries"] = sum(1 for q in planned if q.get("kind") == "equivalence")
    metrics["query_log"] = []
    db.flush()
    provider = search_provider if search_provider is not None else provider_for(settings)
    if provider is None or not getattr(provider, "available", False):
        raise SearchError("missing_key", "Busca automática indisponível: nenhum provedor de busca configurado. "
                          "Um administrador deve definir PRM_RADAR_BRAVE_API_KEY.")
    _phase(db, search, metrics, "searching")
    hits = []
    for item in planned:
        if _cancelled(db, search) or time.monotonic() > deadline: break
        try:
            found = provider.search(item["query"], count=settings.radar_brave_results_per_query)
        except SearchError as exc:
            metrics["errors"] = metrics.get("errors", 0) + 1
            metrics.setdefault("source_errors", []).append({"source": provider.name, "error": str(exc)})
            if exc.code in {"missing_key", "invalid_key", "quota", "rate_limited"}:
                metrics.setdefault("limitations", []).append(str(exc)); break
            continue
        finally:
            metrics["queries"] = int(getattr(provider, "requests_made", 0))
        for hit in found:
            hit.segment, hit.query_kind, hit.anchor = item["segment"], item.get("kind", "discovery"), item.get("anchor") or {}
        hits.extend(found)
        metrics["query_log"].append({"query": item["query"], "segment": item["segment"], "results": len(found),
                                     "kind": item.get("kind", "discovery")})
        search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit()
    metrics["results"] = len(hits)
    known_hosts = {site_host(urlsplit(s).hostname) for s in db.scalars(select(RadarSource.base_url).where(
        RadarSource.organization_id == search.organization_id))}
    excluded_domains = [d.strip().lower() for d in (settings.radar_excluded_domains or "").split(",") if d.strip()]
    # Histórico: páginas já lidas em pesquisas anteriores vão para o fim da fila (prioridade ao não descoberto).
    seen_urls = set(db.scalars(select(RadarEvidence.url).where(RadarEvidence.organization_id == search.organization_id)
                               .distinct()))
    metrics["known_urls_deferred"] = len({canonical_url(h.url) for h in hits} & seen_urls)
    batches, dropped = group_candidates(hits, max_per_domain=settings.radar_max_pages_per_domain,
                                        max_domains=settings.radar_max_domains_per_search, known_hosts=known_hosts,
                                        own_labels=profile.data.get("own_labels", []), excluded_domains=excluded_domains,
                                        seen_urls=seen_urls)
    metrics["sites_found"], metrics["discarded"] = len(batches), metrics.get("discarded", 0) + dropped
    if not batches:
        metrics.setdefault("limitations", []).append("O buscador não retornou páginas de empresas aproveitáveis para as "
                                                     "consultas desta execução.")
    _phase(db, search, metrics, "extracting")
    products_seen, foreign = 0, 0
    scoped = list(criteria.get("segments") or []) if confirmed else []
    out_of_scope, ambiguous = 0, 0
    for batch in batches:
        if _cancelled(db, search) or time.monotonic() > deadline or products_seen >= search.max_products: break
        source = _discovered_source(db, search, batch, getattr(provider, "code", "search"))
        target = SimpleNamespace(base_url=source.base_url, name=source.name, config={"seed_urls": batch.urls},
                                 rate_limit_seconds=source.rate_limit_seconds or 2)
        result = _discover_source(db, search, source, target, search.max_products - products_seen, provider_factory, metrics,
                                  deadline)
        if result is None:
            search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit(); continue
        by_url = {canonical_url(h.url): h for h in batch.hits}
        for observed in result.products:
            if products_seen >= search.max_products or _cancelled(db, search): break
            if not is_brazilian(observed, batch.host):
                foreign += 1; continue
            hit = by_url.get(observed["source_url"]) or (batch.hits[0] if batch.hits else None)
            fit = segment_fit(observed, profile, scoped, hit.segment if hit else None) if scoped else "in"
            if fit == "out":
                # Claramente de outro segmento: não é gravado (a pesquisa foi restrita pelo usuário).
                out_of_scope += 1
                if len(metrics.setdefault("out_of_scope_examples", [])) < 5:
                    metrics["out_of_scope_examples"].append((observed.get("title") or "")[:120])
                continue
            ambiguous += fit == "ambiguous"
            discovery = {"provider": getattr(provider, "code", "search"), "query": hit.query if hit else "",
                         "segment": hit.segment if hit else "", "rank": hit.rank if hit else None,
                         "query_kind": hit.query_kind if hit else "", "anchor": hit.anchor if hit else {},
                         "scope": fit}
            _persist_observed(db, search, source, observed, touched, discovery=discovery)
            products_seen += 1
        metrics["extracted"], metrics["foreign_discarded"] = products_seen, foreign
        if scoped: metrics["out_of_scope_discarded"], metrics["scope_ambiguous"] = out_of_scope, ambiguous
        search.metrics = json.loads(json.dumps(metrics, default=str)); db.commit()
    if time.monotonic() > deadline:
        _time_limit(metrics, settings)


def execute_search(db, identifier, settings, provider_factory=None, search_provider=None):
    search = db.get(RadarSearch, identifier)
    if not search or search.status not in {"queued", "running"}: return search
    if search.cancel_requested:
        search.status, search.finished_at = "cancelled", now(); db.commit(); return search
    search.status, search.started_at, search.error = "running", search.started_at or now(), ""; db.commit()
    # Deep copy: lists inside the JSON column must not be mutated in place (the change would not be persisted).
    metrics = json.loads(json.dumps(search.metrics or {}, default=str))
    touched = {}
    provider_factory = provider_factory or (lambda: ConfiguredSiteProvider(settings))
    auto = (search.criteria or {}).get("mode") == "auto"
    try:
        profile = None
        if auto:
            _phase(db, search, metrics, "catalog")
            profile = _safe_profile(db, search.organization_id)
            db.commit()
            _execute_auto(db, search, settings, metrics, provider_factory, search_provider, touched, profile)
        else:
            _execute_sites(db, search, settings, metrics, provider_factory, touched)
        if touched:
            _phase(db, search, metrics, "ranking")
            profile = profile or _safe_profile(db, search.organization_id)
            db.flush()
            states = discovery_states(db, search.organization_id, list(touched), search.id)
            fresh = {pid for pid, s in states.items() if s["state"] == "new"}
            metrics["new_products"] = len(fresh)
            metrics["new_sources"] = sum(s["state"] == "new_source" for s in states.values())
            metrics["known_products"] = sum(s["state"] == "known" for s in states.values())
            # Produto já descoberto antes não volta a contar como novidade/equivalente "novo" desta pesquisa.
            metrics["novelties"] = _rank_touched(db, search, touched, profile, count_only=fresh)
            counts = getattr(search, "equivalents", {}) or {}
            metrics["equivalents_confirmed"], metrics["equivalents_possible"] = counts.get("confirmed", 0), counts.get("possible", 0)
        metrics["products"] = len(touched)
        search.status = "cancelled" if search.cancel_requested else "completed"
        if auto and search.status == "completed": metrics["phase"] = "done"
    except SearchError as exc:
        db.rollback(); search = db.get(RadarSearch, identifier)
        search.status, search.error = "failed", str(exc)
        metrics.setdefault("limitations", []).append(str(exc))
    except Exception:
        # Detalhe técnico só no log: search.error é exibido a qualquer vendedor da organização.
        log.exception("Falha ao executar a pesquisa do Radar %s", identifier)
        db.rollback(); search = db.get(RadarSearch, identifier)
        search.status, search.error = "failed", GENERIC_FAILURE
    search.metrics, search.finished_at = json.loads(json.dumps(metrics, default=str)), now(); db.commit(); db.refresh(search)
    return search


def search_evidence(db, organization_id, search_id, product_ids):
    """Fontes (empresa + URL) em que CADA produto apareceu NAQUELA pesquisa (o produto guarda só a mais recente)."""
    if not search_id or not product_ids: return {}
    out = {}
    for product_id, url, company in db.execute(select(RadarEvidence.product_id, RadarEvidence.url, RadarEvidence.source_company)
            .where(RadarEvidence.organization_id == organization_id, RadarEvidence.search_id == search_id,
                   RadarEvidence.product_id.in_(list(product_ids))).order_by(RadarEvidence.first_seen_at)):
        out.setdefault(product_id, []).append({"url": url, "source_company": company or ""})
    return out


def search_overview(db, organization_id, search):
    """Indicadores SÓ da pesquisa: produtos ligados a ela pelas evidências (sem duplicar registros)."""
    ids = list(dict.fromkeys(db.scalars(select(RadarEvidence.product_id).where(
        RadarEvidence.organization_id == organization_id, RadarEvidence.search_id == search.id))))
    products = list(db.scalars(select(RadarProduct).where(RadarProduct.organization_id == organization_id,
                                                          RadarProduct.id.in_(ids)))) if ids else []
    states = discovery_states(db, organization_id, ids, search.id)
    sites = db.scalar(select(func.count(func.distinct(RadarEvidence.source_id))).where(
        RadarEvidence.organization_id == organization_id, RadarEvidence.search_id == search.id)) or 0
    opportunities = db.scalar(select(func.count()).select_from(RadarOpportunity).where(
        RadarOpportunity.organization_id == organization_id, RadarOpportunity.product_id.in_(ids),
        RadarOpportunity.status != "discarded")) if ids else 0
    equivalent = [p for p in products if p.equivalence_level in ("confirmed", "possible")]
    return {"scope": "search", "search_id": str(search.id), "status": search.status, "created_at": search.created_at,
            "finished_at": search.finished_at, "criteria": search.criteria or {},
            "products": len(products), "discovered_sites": sites, "searches": 1,
            "novelties": sum(p.comparison_status == "potential_novelty" and p.equivalence_level not in ("confirmed", "possible")
                             for p in products),
            "equivalents": len(equivalent), "equivalents_confirmed": sum(p.equivalence_level == "confirmed" for p in products),
            "equivalents_new_brand": sum(p.novelty_kind in ("equivalent_other_brand", "possible_equiv_other_brand") for p in equivalent),
            "opportunities": opportunities or 0,
            "new_products": sum(s["state"] == "new" for s in states.values()),
            "new_sources": sum(s["state"] == "new_source" for s in states.values()),
            "known_products": sum(s["state"] == "known" for s in states.values()),
            "last_update": search.finished_at or search.started_at or search.created_at}


def overview(db, organization_id):
    count = lambda model, *where: db.scalar(select(func.count()).select_from(model).where(
        model.organization_id == organization_id, *where)) or 0
    profile = get_profile(db, organization_id)
    data = (profile.data or {}) if profile else {}
    excluded = set(profile.excluded or []) if profile else set()
    last = db.scalar(select(func.max(RadarSearch.finished_at)).where(RadarSearch.organization_id == organization_id))
    return {"products": count(RadarProduct), "sources": count(RadarSource, RadarSource.active.is_(True),
                                                              RadarSource.source_type != "discovered"),
            "discovered_sites": count(RadarSource, RadarSource.source_type == "discovered"),
            "novelties": count(RadarProduct, RadarProduct.comparison_status == "potential_novelty",
                               or_(RadarProduct.equivalence_level.is_(None), RadarProduct.equivalence_level == "incompatible")),
            "equivalents": count(RadarProduct, RadarProduct.equivalence_level.in_(("confirmed", "possible"))),
            "equivalents_confirmed": count(RadarProduct, RadarProduct.equivalence_level == "confirmed"),
            "equivalents_new_brand": count(RadarProduct, RadarProduct.equivalence_level.in_(("confirmed", "possible")),
                                           RadarProduct.novelty_kind.in_(("equivalent_other_brand", "possible_equiv_other_brand"))),
            "opportunities": count(RadarOpportunity, RadarOpportunity.status != "discarded"),
            "searches": count(RadarSearch), "catalog_items": data.get("catalog_items", 0), "scope": "all",
            "segments": len([s for s in data.get("segments", []) if s["key"] not in excluded]),
            "last_update": last}


def responsible(db, organization_id, identifier):
    if identifier is None: return None
    user = db.scalar(select(User).where(User.id == identifier, User.organization_id == organization_id, User.active.is_(True)))
    if not user: raise ValueError("Responsável não pertence à organização ou está inativo.")
    return user


def save_opportunity(db, user, product, status="new", priority="normal", notes="", responsible_user_id=None):
    if status not in STATUSES or priority not in PRIORITIES: raise ValueError("Situação ou prioridade inválida.")
    responsible(db, user.organization_id, responsible_user_id)
    value = db.scalar(select(RadarOpportunity).where(RadarOpportunity.organization_id == user.organization_id,
                                                       RadarOpportunity.product_id == product.id))
    if user.role not in MANAGERS:
        # Vendedor só assume para si e só altera oportunidades livres ou já suas (mesma regra do Planner).
        if responsible_user_id not in (None, user.id) or (value and value.responsible_user_id not in (None, user.id)):
            raise ValueError("Somente gestores atribuem ou alteram oportunidades de outra pessoa.")
    before = {"status": value.status, "priority": value.priority, "responsible_user_id": str(value.responsible_user_id) if value.responsible_user_id else None} if value else None
    if not value:
        value = RadarOpportunity(organization_id=user.organization_id, product_id=product.id, created_by_id=user.id,
                                 updated_by_id=user.id)
        db.add(value); db.flush()
    value.status, value.priority, value.notes = status, priority, notes[:5000]
    value.responsible_user_id, value.updated_by_id = responsible_user_id, user.id
    db.add(RadarHistory(organization_id=user.organization_id, product_id=product.id, opportunity_id=value.id,
                        actor_id=user.id, event="opportunity_created" if before is None else "opportunity_updated",
                        data={"before": before, "after": {"status": status, "priority": priority,
                              "responsible_user_id": str(responsible_user_id) if responsible_user_id else None}}))
    db.commit(); db.refresh(value); return value
