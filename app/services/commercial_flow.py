"""Fluxo comercial: concorrente -> produto descoberto -> tarefa no Planner -> fornecedor em análise -> Base ativa.

Nada aqui cria armazenamento paralelo:
- Concorrente = `RadarSource` do tipo site configurado (sem adaptador de catálogo de fabricante), marcado em
  `config.competitor`; a coleta é uma `RadarSearch` comum executada pelo worker do Radar (robots.txt, SSRF, 429...).
- Produto descoberto = `RadarProduct` + `RadarEvidence` (a evidência liga produto, concorrente e coleta).
- Tarefa = `Activity` do Planner (mesma criação, alertas e notificações do Planner), com `details.research`.
- Fornecedor = `Supplier` criado pela pessoa (nunca automaticamente), na etapa Em análise, com `data.origin`.
Os vínculos ficam nos dois lados (tarefa e fornecedor) e cada passo grava histórico (Planner, fornecedor e Radar).
"""
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.identity import User
from app.models.meetings import Activity, ActivityAudit
from app.models.product_radar import RadarEvidence, RadarHistory, RadarMatch, RadarProduct, RadarSearch, RadarSource
from app.models.suppliers import Supplier
from app.services.access import MANAGERS

RESEARCH_ORIGIN = "radar_concorrente"
OPEN_STATUSES = ("todo", "in_progress", "waiting_external", "blocked")
STATUS_LABELS = {"todo": "A fazer", "in_progress": "Em andamento", "waiting_external": "Aguardando parceiro",
                 "blocked": "Bloqueada", "done": "Concluída", "cancelled": "Cancelada"}
MAX_PRODUCTS_PER_REQUEST = 100
MAX_TASKS_PER_REQUEST = 50
SPEC_LIMIT = 40


def now():
    return datetime.now(timezone.utc)


def iso(value):
    return value.isoformat() if value else None


# ------------------------------------------------------------------------------------------------ concorrentes

def is_competitor(source):
    return source.source_type == "configured_site" and not (source.config or {}).get("catalog_adapter")


def competitor_scope(db, organization_id, identifier):
    source = db.scalar(select(RadarSource).where(RadarSource.id == identifier, RadarSource.organization_id == organization_id))
    if source is None or not is_competitor(source):
        raise HTTPException(404, "Concorrente não encontrado nesta organização.")
    return source


def competitors(db, organization_id):
    rows = db.scalars(select(RadarSource).where(RadarSource.organization_id == organization_id,
                                               RadarSource.source_type == "configured_site").order_by(RadarSource.name))
    return [s for s in rows if is_competitor(s)]


def source_stats(db, organization_id, source_ids):
    if not source_ids:
        return {}
    out = {sid: {"products": 0, "last_seen_at": None} for sid in source_ids}
    for source_id, products, last in db.execute(
            select(RadarEvidence.source_id, func.count(func.distinct(RadarEvidence.product_id)), func.max(RadarEvidence.last_seen_at))
            .where(RadarEvidence.organization_id == organization_id, RadarEvidence.source_id.in_(source_ids))
            .group_by(RadarEvidence.source_id)):
        out[source_id] = {"products": products, "last_seen_at": last}
    return out


def source_searches(db, organization_id, source_id, limit=10):
    """Coletas que incluíram o concorrente (as mais recentes primeiro)."""
    wanted, out = str(source_id), []
    for search in db.scalars(select(RadarSearch).where(RadarSearch.organization_id == organization_id)
                             .order_by(RadarSearch.created_at.desc()).limit(300)):
        if wanted in ((search.criteria or {}).get("source_ids") or []):
            out.append(search)
            if len(out) >= limit:
                break
    return out


def serialize_search_brief(search):
    metrics = search.metrics or {}
    return {"id": str(search.id), "status": search.status, "created_at": iso(search.created_at),
            "started_at": iso(search.started_at), "finished_at": iso(search.finished_at),
            "keyword": (search.criteria or {}).get("keyword", ""), "max_products": search.max_products,
            "pages": metrics.get("pages", 0), "extracted": metrics.get("extracted", 0), "errors": metrics.get("errors", 0),
            "limitations": (metrics.get("limitations") or [])[:8], "error": search.error or "",
            # Detalhe para a tela: o que a coleta fez, por que páginas foram descartadas e o andamento ao vivo.
            "discarded": metrics.get("discarded", 0), "notes": (metrics.get("notes") or [])[:8],
            "discard_reasons": [{"reason": reason, "count": info.get("count", 0), "examples": (info.get("examples") or [])[:3]}
                                for reason, info in sorted((metrics.get("discard_reasons") or {}).items(),
                                                           key=lambda item: -item[1].get("count", 0))][:8],
            "source_errors": (metrics.get("source_errors") or [])[:5],
            "live": metrics.get("live") if search.status in ("queued", "running") else None}


def serialize_competitor(source, stats=None, searches=()):
    config = source.config or {}
    competitor = config.get("competitor") or {}
    last = searches[0] if searches else None
    return {"id": str(source.id), "name": source.name, "base_url": source.base_url, "region": source.region,
            "active": source.active, "rate_limit_seconds": source.rate_limit_seconds,
            "segment": competitor.get("segment", ""), "notes": competitor.get("notes", ""),
            "kind": competitor.get("kind") or "concorrente",   # cadastros antigos: concorrente
            "catalog_urls": config.get("seed_urls") or [], "follow_links": bool(config.get("follow_links")),
            "marked_competitor": bool(competitor), "paused_until": config.get("paused_until"),
            "last_checked_at": iso(source.last_checked_at),
            "products": (stats or {}).get("products", 0), "last_seen_at": iso((stats or {}).get("last_seen_at")),
            "last_search": serialize_search_brief(last) if last else None,
            "running": bool(last and last.status in ("queued", "running"))}


# ----------------------------------------------------------------------------------- produtos de um concorrente

def _evidence_by_product(db, organization_id, product_ids, source_ids=None):
    if not product_ids:
        return {}
    query = select(RadarEvidence, RadarSource.name).join(RadarSource, RadarSource.id == RadarEvidence.source_id).where(
        RadarEvidence.organization_id == organization_id, RadarEvidence.product_id.in_(list(product_ids)))
    if source_ids is not None:
        query = query.where(RadarEvidence.source_id.in_(list(source_ids)))
    out = {}
    for evidence, source_name in db.execute(query.order_by(RadarEvidence.first_seen_at)):
        out.setdefault(evidence.product_id, []).append({
            "source_id": str(evidence.source_id), "competitor": evidence.source_company or source_name, "url": evidence.url,
            "search_id": str(evidence.search_id), "first_seen_at": iso(evidence.first_seen_at), "last_seen_at": iso(evidence.last_seen_at)})
    return out


def _ours(match):
    """Melhor item do NOSSO catálogo citado pela comparação (nome e SKU; nada de concorrente)."""
    related = (match.related or []) if match else []
    best = next((r for r in related if r.get("name")), None)
    return {"name": best.get("name", ""), "sku": best.get("sku", "") or best.get("record_key", ""), "level": best.get("level", ""),
            "score": best.get("score")} if best else None


def visible_research(db, user):
    """Tarefas de pesquisa de concorrente que a pessoa pode ver (mesma regra do Planner)."""
    from app.services.meeting_activities import activity_query
    query = activity_query(user).where(Activity.details["origin"].as_string() == RESEARCH_ORIGIN)
    return list(db.scalars(query.order_by(Activity.created_at.desc()).limit(2000)))


def visible_suppliers(db, user, ids):
    ids = [i for i in ids if i]
    if not ids:
        return {}
    query = select(Supplier).where(Supplier.organization_id == user.organization_id, Supplier.id.in_(ids))
    if user.role not in MANAGERS:
        query = query.where(Supplier.responsible_user_id == user.id)
    return {s.id: s for s in db.scalars(query)}


def supplier_brief(supplier):
    from app.services.suppliers import STAGES
    approval = (supplier.data or {}).get("approval") or {}
    return {"id": str(supplier.id), "name": supplier.name, "stage": supplier.stage, "stage_label": STAGES.get(supplier.stage, supplier.stage),
            "archived": supplier.archived_at is not None, "approved_at": approval.get("approved_at"),
            "approved_by": approval.get("approved_by_name"), "url": f"/fornecedores?fornecedor={supplier.id}"}


def product_trace(db, user, product_ids, research=None):
    """Para cada produto: tarefas do Planner que o investigam e fornecedores vinculados (com etapa e aprovação)."""
    wanted = {str(p) for p in product_ids}
    research = visible_research(db, user) if research is None else research
    names = {u.id: u.name for u in db.scalars(select(User).where(User.organization_id == user.organization_id))}
    supplier_ids = set()
    for activity in research:
        for link in (activity.details or {}).get("linked_suppliers") or []:
            try: supplier_ids.add(uuid.UUID(link.get("supplier_id")))
            except (TypeError, ValueError): pass
    suppliers = visible_suppliers(db, user, supplier_ids)
    out = {}
    for activity in research:
        details = activity.details or {}
        ids = set(details.get("research_product_ids") or []) & wanted
        if not ids:
            continue
        task = {"activity_id": str(activity.id), "title": activity.title, "status": activity.status,
                "status_label": STATUS_LABELS.get(activity.status, activity.status),
                "assignee": names.get(activity.assignee_user_id, ""), "assignee_user_id": str(activity.assignee_user_id) if activity.assignee_user_id else None,
                "due_date": iso(activity.due_date) or iso(activity.due_at), "priority": details.get("priority", "normal"),
                "url": f"/planner?activity={activity.id}", "open": activity.status in OPEN_STATUSES}
        linked = []
        for link in details.get("linked_suppliers") or []:
            try: supplier = suppliers.get(uuid.UUID(link.get("supplier_id")))
            except (TypeError, ValueError): supplier = None
            if supplier and (not link.get("product_ids") or set(link["product_ids"]) & ids):
                linked.append(supplier_brief(supplier))
        for pid in ids:
            slot = out.setdefault(pid, {"tasks": [], "suppliers": []})
            slot["tasks"].append(task)
            for brief in linked:
                if brief["id"] not in {s["id"] for s in slot["suppliers"]}:
                    slot["suppliers"].append(brief)
    return out


def _competitor_query(db, user, source, q="", search_id=None, only_new=False):
    org = user.organization_id
    ids_query = select(RadarEvidence.product_id).where(RadarEvidence.organization_id == org, RadarEvidence.source_id == source.id)
    if search_id:
        ids_query = ids_query.where(RadarEvidence.search_id == search_id)
    query = select(RadarProduct).where(RadarProduct.organization_id == org, RadarProduct.id.in_(ids_query))
    if q:
        # % e _ digitados pelo usuário são literais (escape explícito: SQLite não tem caractere de escape padrão).
        term = "%" + q[:120].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        from sqlalchemy import or_
        query = query.where(or_(*(column.ilike(term, escape="\\") for column in (
            RadarProduct.title, RadarProduct.brand, RadarProduct.model, RadarProduct.part_number, RadarProduct.category))))
    if only_new:
        query = query.where(RadarProduct.comparison_status.in_(("potential_novelty", "undetermined")))
    return query


SELECT_ALL_LIMIT = MAX_PRODUCTS_PER_REQUEST


def competitor_product_ids(db, user, source, q="", search_id=None, only_new=False):
    """"Selecionar todos": identificação mínima de TODOS os produtos do filtro atual (até o limite de um envio)."""
    query = _competitor_query(db, user, source, q, search_id, only_new)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    values = list(db.scalars(query.order_by(RadarProduct.last_seen_at.desc(), RadarProduct.title).limit(SELECT_ALL_LIMIT)))
    return {"total": total, "limit": SELECT_ALL_LIMIT, "truncated": total > SELECT_ALL_LIMIT,
            "items": [{"id": str(v.id), "title": v.title, "brand": v.brand, "model": v.model, "part_number": v.part_number,
                       "image_url": v.image_url if (v.image_url or "").startswith(("https://", "http://")) else "",
                       "competitor_id": str(source.id), "competitor_name": source.name, "search_id": str(search_id) if search_id else ""}
                      for v in values]}


def competitor_products(db, user, source, q="", search_id=None, page=1, page_size=24, only_new=False):
    org = user.organization_id
    query = _competitor_query(db, user, source, q, search_id, only_new)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    values = list(db.scalars(query.order_by(RadarProduct.last_seen_at.desc(), RadarProduct.title).limit(page_size).offset((page - 1) * page_size)))
    ids = [v.id for v in values]
    evidence = _evidence_by_product(db, org, ids, [source.id])
    matches = {m.product_id: m for m in db.scalars(select(RadarMatch).where(RadarMatch.organization_id == org, RadarMatch.product_id.in_(ids)))} if ids else {}
    trace = product_trace(db, user, ids)
    items = [{**serialize_competitor_product(v, evidence.get(v.id, []), matches.get(v.id), trace.get(str(v.id))),
              "competitor_id": str(source.id), "competitor_name": source.name, "search_id": str(search_id) if search_id else ""}
             for v in values]
    return {"items": items, "total": total, "page": page, "pages": max(1, (total + page_size - 1) // page_size)}


COMPARISON_LABELS = {"registered": "Já cadastrado no nosso catálogo", "possible_duplicate": "Possível duplicado do nosso catálogo",
                     "equivalent": "Equivalente a um item nosso", "potential_novelty": "Não encontrado no nosso catálogo",
                     "undetermined": "Correspondência não determinada"}


def serialize_competitor_product(product, evidence, match, trace):
    from app.services.radar_equivalence import EQUIVALENCE_LABELS
    image = product.image_url if (product.image_url or "").startswith(("https://", "http://")) else ""
    first = min((e["first_seen_at"] for e in evidence if e["first_seen_at"]), default=iso(product.first_seen_at))
    last = max((e["last_seen_at"] for e in evidence if e["last_seen_at"]), default=iso(product.last_seen_at))
    return {"id": str(product.id), "title": product.title, "brand": product.brand, "manufacturer": product.manufacturer,
            "model": product.model, "part_number": product.part_number, "category": product.category,
            "description": (product.description or "")[:600], "image_url": image,
            "specifications": dict(list((product.specifications or {}).items())[:SPEC_LIMIT]),
            "specifications_total": len(product.specifications or {}),
            "price": float(product.price) if product.price is not None else None, "currency": product.currency,
            "source_url": (evidence[-1]["url"] if evidence else product.source_url), "evidence": evidence,
            "collected_first_at": first, "collected_at": last,
            "comparison_status": product.comparison_status,
            "comparison_label": COMPARISON_LABELS.get(product.comparison_status, product.comparison_status),
            "comparison_justification": product.comparison_justification,
            "equivalence_level": product.equivalence_level,
            "equivalence_label": EQUIVALENCE_LABELS.get(product.equivalence_level or "", ""),
            "ours": _ours(match), "tasks": (trace or {}).get("tasks", []), "suppliers": (trace or {}).get("suppliers", [])}


# ------------------------------------------------------------------------------------------- tarefas no Planner

def research_products(db, user, product_ids):
    ids = list(dict.fromkeys(product_ids))
    if not ids:
        raise HTTPException(422, "Selecione ao menos um produto.")
    if len(ids) > MAX_PRODUCTS_PER_REQUEST:
        raise HTTPException(422, f"Selecione no máximo {MAX_PRODUCTS_PER_REQUEST} produtos por envio.")
    rows = {p.id: p for p in db.scalars(select(RadarProduct).where(RadarProduct.organization_id == user.organization_id,
                                                                 RadarProduct.id.in_(ids)))}
    if len(rows) != len(ids):
        raise HTTPException(404, "Um dos produtos selecionados não existe nesta organização.")
    return [rows[i] for i in ids]


def snapshot(db, user, products):
    """Retrato do produto no momento do envio (o Radar pode reobservar depois; o vínculo por id leva ao dado atual)."""
    competitor_ids = {s.id for s in competitors(db, user.organization_id)}
    evidence = _evidence_by_product(db, user.organization_id, [p.id for p in products])
    out = []
    for p in products:
        found = evidence.get(p.id, [])
        links = [e for e in found if uuid.UUID(e["source_id"]) in competitor_ids] or found
        out.append({"id": str(p.id), "title": p.title, "brand": p.brand, "manufacturer": p.manufacturer, "model": p.model,
                    "part_number": p.part_number, "category": p.category,
                    "specifications": dict(list((p.specifications or {}).items())[:SPEC_LIMIT]),
                    "image_url": p.image_url if (p.image_url or "").startswith(("https://", "http://")) else "",
                    "competitors": [{"source_id": e["source_id"], "name": e["competitor"], "url": e["url"],
                                     "collected_at": e["last_seen_at"]} for e in links][:10],
                    "comparison_status": p.comparison_status})
    return out


def _spec_line(specs, limit=8):
    items = [f"{k}: {v}" for k, v in list((specs or {}).items())[:limit] if str(v).strip()]
    return "; ".join(items)


def describe(objective, notes, products):
    lines = []
    if objective: lines += ["Objetivo: " + objective.strip(), ""]
    if notes: lines += ["Observações: " + notes.strip(), ""]
    lines.append(f"Produtos ({len(products)}):")
    for n, p in enumerate(products, 1):
        identity = " · ".join(x for x in (p["brand"] and "Marca " + p["brand"], p["model"] and "Modelo " + p["model"],
                                         p["part_number"] and "Código " + p["part_number"]) if x)
        lines.append(f"{n}. {p['title']}" + (f" — {identity}" if identity else ""))
        if p["category"]: lines.append("   Categoria: " + p["category"])
        for c in p["competitors"][:3]:
            lines.append(f"   Concorrente: {c['name']} — {c['url']}")
        spec = _spec_line(p["specifications"])
        if spec: lines.append("   Especificações: " + spec)
    lines += ["", "Origem: Web Scraping de Concorrentes (Radar de Produtos). Abra a tarefa no Planner para ver os produtos e as fontes."]
    text = "\n".join(lines)
    if len(text) > 9500:   # a edição da tarefa aceita até 10.000 caracteres; a lista completa fica nos produtos vinculados
        text = text[:9300].rsplit("\n", 1)[0] + "\n… (lista completa em “Produtos investigados”, na própria tarefa)"
    return text


def duplicates(db, user, product_ids, assignee_id):
    """Tarefas abertas de pesquisa, do mesmo responsável, que já incluem algum dos produtos."""
    wanted = {str(p) for p in product_ids}
    from app.services.meeting_activities import operational_activity
    rows = db.scalars(select(Activity).where(Activity.organization_id == user.organization_id, operational_activity(),
                                             Activity.assignee_user_id == assignee_id, Activity.status.in_(OPEN_STATUSES),
                                             Activity.details["origin"].as_string() == RESEARCH_ORIGIN))
    out = []
    for activity in rows:
        common = wanted & set((activity.details or {}).get("research_product_ids") or [])
        if common:
            out.append({"activity_id": str(activity.id), "title": activity.title, "status": activity.status,
                        "due_date": iso(activity.due_date) or iso(activity.due_at), "product_ids": sorted(common),
                        "url": f"/planner?activity={activity.id}"})
    return out


def create_research_tasks(db, user, body):
    """Cria tarefas reais do Planner (agrupada ou uma por produto). O chamador faz o commit."""
    from app.services.meeting_activities import audit, sync_alerts
    from app.services.planner_hub import container, eligible_assignee
    products = research_products(db, user, body.product_ids)
    assignee = eligible_assignee(db, user, body.assignee_user_id)
    if not body.due_date and not body.no_deadline_accepted:
        raise HTTPException(422, "Informe o prazo ou marque explicitamente “sem prazo”.")
    if body.mode == "per_product" and len(products) > MAX_TASKS_PER_REQUEST:
        raise HTTPException(422, f"Uma tarefa por produto aceita no máximo {MAX_TASKS_PER_REQUEST} produtos; use a tarefa agrupada.")
    found = duplicates(db, user, [p.id for p in products], assignee.id)
    duplicated = {pid for d in found for pid in d["product_ids"]}
    if found and body.duplicate_policy == "review":
        raise HTTPException(409, {"code": "duplicates", "message": "Já existem tarefas abertas para estes produtos com o mesmo responsável.",
                                  "duplicates": found})
    if body.duplicate_policy == "skip":
        products = [p for p in products if str(p.id) not in duplicated]
        if not products:
            raise HTTPException(409, {"code": "all_duplicates", "message": "Todos os produtos já têm tarefa aberta com este responsável.",
                                      "duplicates": found})
    items = snapshot(db, user, products)
    meeting, run = container(db, user)
    competitor_names = sorted({c["name"] for p in items for c in p["competitors"] if c["name"]})
    groups = [items] if body.mode == "grouped" else [[p] for p in items]
    created = []
    for group in groups:
        if body.title and body.mode == "grouped":
            title = body.title.strip()
        elif body.title and len(group) == 1:
            title = f"{body.title.strip()}: {group[0]['title']}"
        elif len(group) == 1:
            title = "Pesquisar fornecedor internacional: " + group[0]["title"]
        else:
            where = competitor_names[0] if len(competitor_names) == 1 else f"{len(competitor_names)} concorrentes"
            title = f"Pesquisar fornecedores internacionais para {len(group)} produtos de {where}"
        title = title[:240]
        ids = [p["id"] for p in group]
        details = {"planner_kind": "task", "origin": RESEARCH_ORIGIN, "priority": body.priority, "created_in_planner": True,
                   "edited_by_human": True, "research_product_ids": ids,
                   "research": {"objective": body.objective.strip(), "notes": body.notes.strip(), "mode": body.mode,
                                "products": group, "competitors": sorted({c["name"] for p in group for c in p["competitors"] if c["name"]}),
                                "created_by": user.name, "created_at": now().isoformat()},
                   "linked_suppliers": []}
        activity = Activity(organization_id=user.organization_id, meeting_id=meeting.id, analysis_run_id=run.id,
                            proposal_local_id=uuid.uuid4().hex, creator_id=user.id, assignee_user_id=assignee.id, kind="task",
                            title=title, description=describe(body.objective, body.notes, group), approval="published",
                            status="todo", due_date=body.due_date, due_at=None, timezone="America/Sao_Paulo",
                            no_deadline_accepted=bool(body.no_deadline_accepted and not body.due_date), details=details)
        db.add(activity)
        db.flush()
        audit(db, user, activity, "created_from_competitor_research", "Criado a partir do Web Scraping de Concorrentes",
              {"products": ids, "mode": body.mode, "duplicates_reviewed": bool(found)})
        sync_alerts(db, activity, actor=user)   # notificação de atribuição/prazo para o responsável (central existente)
        for pid in ids:
            db.add(RadarHistory(organization_id=user.organization_id, product_id=uuid.UUID(pid), actor_id=user.id,
                                event="planner_task_created", data={"activity_id": str(activity.id), "assignee": assignee.name,
                                                                    "due_date": iso(body.due_date), "priority": body.priority}))
        created.append({"activity_id": str(activity.id), "title": title, "products": len(ids), "url": f"/planner?activity={activity.id}"})
    skipped = sorted(duplicated) if body.duplicate_policy == "skip" else []
    return {"created": created, "skipped_product_ids": skipped, "duplicates": found, "assignee": assignee.name}


def add_products_to_task(db, user, activity_id, product_ids):
    """Reaproveita uma tarefa de pesquisa ABERTA: acrescenta produtos (sem duplicar os que já estão). Sem commit."""
    from app.services.meeting_activities import audit, can_review
    activity = research_activity(db, user, activity_id, lock=True)
    if activity.status not in OPEN_STATUSES:
        raise HTTPException(409, "A tarefa já foi concluída ou cancelada; crie outra.")
    if not can_review(user, activity) and activity.assignee_user_id != user.id:
        raise HTTPException(403, "Sem permissão para alterar esta tarefa.")
    current = list((activity.details or {}).get("research_product_ids") or [])
    products = [p for p in research_products(db, user, product_ids) if str(p.id) not in current]
    if not products:
        return {"activity_id": str(activity.id), "added": 0, "products": len(current), "url": f"/planner?activity={activity.id}"}
    items = snapshot(db, user, products)
    research = dict((activity.details or {}).get("research") or {})
    research["products"] = [*(research.get("products") or []), *items][:MAX_PRODUCTS_PER_REQUEST * 2]
    research["competitors"] = sorted(set(research.get("competitors") or []) | {c["name"] for p in items for c in p["competitors"] if c["name"]})
    ids = current + [p["id"] for p in items]
    activity.details = {**activity.details, "research_product_ids": ids, "research": research}
    activity.description = describe(research.get("objective", ""), research.get("notes", ""), research["products"])
    activity.version += 1
    audit(db, user, activity, "research_products_added", "Produtos acrescentados a partir do Web Scraping de Concorrentes",
          {"added": [p["id"] for p in items]})
    for p in items:
        db.add(RadarHistory(organization_id=user.organization_id, product_id=uuid.UUID(p["id"]), actor_id=user.id,
                            event="planner_task_reused", data={"activity_id": str(activity.id)}))
    return {"activity_id": str(activity.id), "added": len(items), "products": len(ids), "url": f"/planner?activity={activity.id}"}


def research_progress(activity):
    """Resumo para o Planner (gestor acompanha): produtos, fornecedores identificados, em análise e aprovados."""
    details = activity.details or {}
    links = details.get("linked_suppliers") or []
    return {"products": len(details.get("research_product_ids") or []), "suppliers": len(links),
            "approved": sum(1 for l in links if l.get("approved_at"))}


# --------------------------------------------------------------------------------------- tarefa <-> fornecedor

def research_activity(db, user, identifier, lock=False):
    from app.services.meeting_activities import get_activity
    activity = get_activity(db, user, identifier, lock=lock)
    if (activity.details or {}).get("origin") != RESEARCH_ORIGIN:
        raise HTTPException(422, "A tarefa não veio do Web Scraping de Concorrentes.")
    return activity


def link_supplier_origin(db, user, supplier, activity_id=None, product_ids=()):
    """Liga um fornecedor (criado pela pessoa) à tarefa de pesquisa e aos produtos investigados. Sem commit."""
    activity = research_activity(db, user, activity_id, lock=True) if activity_id else None
    research_ids = list((activity.details or {}).get("research_product_ids") or []) if activity else []
    ids = [str(p) for p in product_ids] or research_ids
    if activity and not set(ids) <= set(research_ids):
        raise HTTPException(422, "Os produtos informados não fazem parte da tarefa de pesquisa.")
    products = research_products(db, user, [uuid.UUID(i) for i in ids]) if ids else []
    stamp = now().isoformat()
    origin = {"type": "pesquisa_concorrente", "activity_id": str(activity.id) if activity else None,
              "activity_title": activity.title if activity else "", "linked_at": stamp, "linked_by": str(user.id),
              "products": [{"id": str(p.id), "title": p.title, "brand": p.brand, "model": p.model, "part_number": p.part_number,
                            "source_company": p.source_company, "source_url": p.source_url} for p in products][:MAX_PRODUCTS_PER_REQUEST]}
    supplier.data = {**(supplier.data or {}), "origin": origin}
    from app.services import suppliers as supplier_service
    supplier_service.audit(db, supplier, user, "supplier_origin_linked",
                           {"activity_id": origin["activity_id"], "title": origin["activity_title"], "products": len(products)})
    if activity:
        links = [l for l in (activity.details or {}).get("linked_suppliers") or [] if l.get("supplier_id") != str(supplier.id)]
        links.append({"supplier_id": str(supplier.id), "name": supplier.name, "linked_at": stamp, "linked_by": str(user.id),
                      "product_ids": ids, "stage_at_link": supplier.stage})
        activity.details = {**activity.details, "linked_suppliers": links}
        db.add(ActivityAudit(organization_id=user.organization_id, activity_id=activity.id, meeting_id=activity.meeting_id,
                             actor_id=user.id, action="supplier_linked", reason="Fornecedor potencial identificado",
                             changes={"supplier_id": str(supplier.id), "name": supplier.name, "stage": supplier.stage}))
    for p in products:
        db.add(RadarHistory(organization_id=user.organization_id, product_id=p.id, actor_id=user.id, event="supplier_linked",
                            data={"supplier_id": str(supplier.id), "name": supplier.name, "stage": supplier.stage,
                                  "activity_id": origin["activity_id"]}))
    return origin


def on_supplier_approved(db, user, supplier):
    """Aprovação para a Base ativa fica registrada também na tarefa de origem e no histórico dos produtos."""
    origin = (supplier.data or {}).get("origin") or {}
    approved_at = ((supplier.data or {}).get("approval") or {}).get("approved_at")
    if origin.get("activity_id"):
        try: identifier = uuid.UUID(origin["activity_id"])
        except ValueError: identifier = None
        activity = db.scalar(select(Activity).where(Activity.id == identifier, Activity.organization_id == supplier.organization_id)) if identifier else None
        if activity:
            links = [{**l, "approved_at": approved_at, "approved_by": user.name} if l.get("supplier_id") == str(supplier.id) else l
                     for l in (activity.details or {}).get("linked_suppliers") or []]
            activity.details = {**activity.details, "linked_suppliers": links}
            db.add(ActivityAudit(organization_id=supplier.organization_id, activity_id=activity.id, meeting_id=activity.meeting_id,
                                 actor_id=user.id, action="supplier_approved", reason="Fornecedor aprovado para a Base ativa",
                                 changes={"supplier_id": str(supplier.id), "name": supplier.name, "approved_at": approved_at}))
    for product in origin.get("products") or []:
        try: pid = uuid.UUID(product.get("id"))
        except (TypeError, ValueError): continue
        if db.scalar(select(RadarProduct.id).where(RadarProduct.id == pid, RadarProduct.organization_id == supplier.organization_id)):
            db.add(RadarHistory(organization_id=supplier.organization_id, product_id=pid, actor_id=user.id, event="supplier_approved",
                                data={"supplier_id": str(supplier.id), "name": supplier.name, "approved_at": approved_at}))


def activity_links(db, user, activity):
    """O que a tarefa investiga (produtos atuais e fontes) e o que já se encontrou (fornecedores e etapa)."""
    details = activity.details or {}
    research = details.get("research") or {}
    ids = []
    for value in details.get("research_product_ids") or []:
        try: ids.append(uuid.UUID(value))
        except (TypeError, ValueError): pass
    current = {p.id: p for p in db.scalars(select(RadarProduct).where(RadarProduct.organization_id == user.organization_id,
                                                                    RadarProduct.id.in_(ids)))} if ids else {}
    evidence = _evidence_by_product(db, user.organization_id, list(current))
    snapshots = {p.get("id"): p for p in research.get("products") or []}
    products = []
    for pid in ids:
        product, snap = current.get(pid), snapshots.get(str(pid)) or {}
        products.append({"id": str(pid), "available": product is not None,
                         "title": product.title if product else snap.get("title", ""),
                         "brand": product.brand if product else snap.get("brand", ""),
                         "model": product.model if product else snap.get("model", ""),
                         "part_number": product.part_number if product else snap.get("part_number", ""),
                         "category": product.category if product else snap.get("category", ""),
                         "image_url": (product.image_url if product and (product.image_url or "").startswith(("https://", "http://")) else snap.get("image_url", "")),
                         "specifications": dict(list(((product.specifications if product else snap.get("specifications")) or {}).items())[:SPEC_LIMIT]),
                         "sources": [{"name": e["competitor"], "url": e["url"], "collected_at": e["last_seen_at"]} for e in evidence.get(pid, [])][:10]
                         or [{"name": c.get("name"), "url": c.get("url"), "collected_at": c.get("collected_at")} for c in snap.get("competitors") or []],
                         "collected_at": max((e["last_seen_at"] for e in evidence.get(pid, []) if e["last_seen_at"]), default=None)
                         or next((c.get("collected_at") for c in snap.get("competitors") or [] if c.get("collected_at")), None),
                         "specifications_total": len((product.specifications if product else snap.get("specifications")) or {}),
                         "description": ((product.description if product else "") or "")[:600],
                         "radar_url": f"/concorrentes?produto={pid}"})
    linked_ids = []
    for link in details.get("linked_suppliers") or []:
        try: linked_ids.append(uuid.UUID(link.get("supplier_id")))
        except (TypeError, ValueError): pass
    visible = visible_suppliers(db, user, linked_ids)
    suppliers = []
    for link in details.get("linked_suppliers") or []:
        try: supplier = visible.get(uuid.UUID(link.get("supplier_id")))
        except (TypeError, ValueError): supplier = None
        suppliers.append({**supplier_brief(supplier), "linked_at": link.get("linked_at")} if supplier else
                         {"id": None, "name": "Fornecedor vinculado (sem acesso)", "stage_label": "", "linked_at": link.get("linked_at")})
    return {"activity_id": str(activity.id), "objective": research.get("objective", ""), "notes": research.get("notes", ""),
            "competitors": research.get("competitors", []), "products": products, "suppliers": suppliers,
            "can_create_supplier": activity.status not in ("cancelled",), "status": activity.status, "version": activity.version,
            "status_label": STATUS_LABELS.get(activity.status, activity.status), "progress": research_progress(activity),
            "can_edit": activity.status in OPEN_STATUSES}
