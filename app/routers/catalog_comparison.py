"""API do comparador de catálogos próprios × concorrentes (somente leitura, exceto a revisão humana de pares).

Permissão de preço: preços marcados como ocultos no pacote próprio (e a diferença percentual que os revelaria) só
aparecem para gestores/desenvolvedores — na interface, na API e nas exportações.
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
import time
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import aliased

from app.dependencies import CurrentAuth, DbSession
from app.models.catalog_comparison import CmpCoverage, CmpIssue, CmpObservation, CmpOffer, CmpPair, CmpReview, CmpRun, CmpVariant
from app.services.access import MANAGERS, require_management
from app.services.catalog_comparison import matching
from app.services.catalog_comparison.pipeline import SOURCE_NAMES
from app.services.catalog_comparison.report import STATE_LABELS
from app.services.market_map import BUCKET_STATES
from app.services.security import secrets_match

router = APIRouter(prefix="/api/v1/comparador-catalogos", tags=["Comparador de catálogos"])
PAGE = 50
REVIEW_TO_DECISION = {"mesmo_item": "mesmo_item_confirmado", "alternativa_validada": "alternativa_tecnica_validada",
                      "rejeitado": "rejeitado_em_revisao"}


def csrf_guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "Token CSRF inválido.")


def can_see_prices(user):
    return user.role in MANAGERS


def _run(db, auth, run_id=None):
    from app.services.catalog_comparison.publication import published_run
    run = published_run(db, auth.user.organization_id)
    if run_id and run and run.id != run_id:
        raise HTTPException(409, "A análise publicada mudou. Atualize a página para consultar a nova versão.")
    if run is None:
        raise HTTPException(404, "Nenhuma análise revisada publicada. O processamento e a reconciliação devem terminar antes da publicação.")
    return run


def offer_out(offer, allowed):
    hidden = offer.hidden and not allowed
    return {"condicao": offer.condition, "preco": None if hidden or offer.price is None else str(offer.price), "oculto": hidden,
            "status_preco": offer.price_status, "preco_original": "" if hidden else offer.price_raw,
            "moeda": offer.currency or "não confirmada", "disponibilidade": offer.availability, "disponibilidade_original": offer.availability_raw,
            "estoque_original": offer.stock_raw, "estoque_confiavel": offer.stock_reliable, "unidade_venda": offer.sale_unit,
            "bloqueios": offer.blocks}


def price_out(price, allowed):
    price = dict(price or {})
    if price.get("preco_proprio_oculto") and not allowed:
        price["delta_pct"] = None
        price["oculto"] = True
    return price


def _ilike(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# ---------------------------------------------------------------------------------------------------- leitura
@router.get("/config")
def config(auth: CurrentAuth):
    return {"precos_ocultos_visiveis": can_see_prices(auth.user), "pode_revisar": auth.user.role in MANAGERS,
            "ia": {"habilitada": os.environ.get("PRM_CMP_AI_ENABLED", "").lower() in {"1", "true", "sim"},
                   "observacao": "opcional e desativada por padrão; a análise nunca depende de IA"},
            "estados": STATE_LABELS, "decisoes": matching.DECISION_LABELS, "fontes": SOURCE_NAMES,
            "grupos": {"temos": "Temos igual ou equivalente", "lacuna": "Não temos · lacuna", "pendente": "Inconclusivo ou pendente"}}


@router.get("/overview")
def overview(db: DbSession, auth: CurrentAuth, run_id: uuid.UUID | None = None):
    run = _run(db, auth, run_id)
    counts = run.counts or {}
    families = {}
    for row in counts.get("matriz", []):
        if row["direction"] != "externo":
            continue
        entry = families.setdefault(row["family"], {"family": row["family"], "total": 0, "estados": {}, "fontes": {}})
        entry["total"] += row["total"]
        entry["fontes"][row["source"]] = row["total"]
        for state, n in row["estados"].items():
            entry["estados"][state] = entry["estados"].get(state, 0) + n
    totals = {}
    for direction, source, state, n in counts.get("estados", []):
        totals.setdefault(f"{direction}:{source}", {})[state] = n
    # Caminho do relatório no servidor nunca sai da API: gestores veem só o nome do arquivo; vendedores, nada.
    report = os.path.basename(str(run.report_path).replace("\\", "/")) if run.report_path and auth.user.role in MANAGERS else None
    return {"run": {"id": str(run.id), "concluida_em": run.finished_at, "duracao_s": float(run.duration_seconds or 0),
                    "versoes": counts.get("versoes"), "relatorio": report, "tempos": counts.get("tempos")},
            "coverage_metrics": counts.get("coverage_metrics", []),
            "fontes": counts.get("fontes", {}), "fontes_ausentes": counts.get("fontes_ausentes", []),
            "estados": totals, "familias": sorted(families.values(), key=lambda f: -f["total"]),
            "decisoes": counts.get("decisoes", {}), "pares": counts.get("pares", 0),
            "pares_preco_comparavel": counts.get("pares_preco_comparavel", 0), "bloqueios_preco": counts.get("bloqueios_preco", {}),
            "conflitos_ean": counts.get("conflitos_ean", 0), "verificacoes": counts.get("verificacoes", []),
            "registros_cobertura": counts.get("registros_cobertura", 0), "qualidade": counts.get("qualidade", {})}


@router.get("/families")
def families(db: DbSession, auth: CurrentAuth, run_id: uuid.UUID | None = None):
    run = _run(db, auth, run_id)
    profiles = (run.profiles or {}).get("perfis", {})
    return {"versao_perfis": (run.profiles or {}).get("versao"), "matriz": (run.counts or {}).get("matriz", []),
            "perfis": {f: {"status": p.get("status"), "origem": p.get("origem"), "obrigatorios": p.get("obrigatorios", []),
                           "impeditivos": p.get("impeditivos", []), "relevantes": p.get("relevantes", []), "nota": p.get("nota", "")}
                       for f, p in profiles.items()},
            "fila_requisitos": (run.counts or {}).get("fila_requisitos", [])}


GROUPS = Literal["", "temos", "lacuna", "pendente"]


def _coverage_query(run, direction="", source="", family="", state="", q="", grupo=""):
    query = (select(CmpCoverage, CmpVariant.title, CmpVariant.brand, CmpVariant.url)
             .join(CmpVariant, CmpVariant.id == CmpCoverage.variant_id).where(CmpCoverage.run_id == run.id))
    if direction: query = query.where(CmpCoverage.direction == direction)
    if source: query = query.where(CmpCoverage.source_code == source)
    if family: query = query.where(CmpCoverage.family == ("" if family == "(pendente)" else family))
    if state: query = query.where(CmpCoverage.state == state)
    if grupo: query = query.where(CmpCoverage.state.in_(BUCKET_STATES[grupo]))      # parcelas do mapa competitivo
    if q: query = query.where(or_(CmpVariant.title.ilike(_ilike(q)), CmpCoverage.local_key.ilike(_ilike(q))))
    return query


@router.get("/coverage")
def coverage(db: DbSession, auth: CurrentAuth, direction: Literal["", "externo", "proprio"] = "", source: str = "", family: str = "",
             state: str = "", q: str = Query("", max_length=120), page: int = Query(1, ge=1, le=10000), run_id: uuid.UUID | None = None,
             grupo: GROUPS = ""):
    run = _run(db, auth, run_id)
    query = _coverage_query(run, direction, source, family, state, q, grupo)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(query.order_by(CmpCoverage.source_code, CmpCoverage.local_key).offset((page - 1) * PAGE).limit(PAGE)).all()
    return {"total": total, "pagina": page, "por_pagina": PAGE, "itens": [
        {"id": str(c.id), "chave": c.local_key, "sentido": c.direction, "fonte": c.source_code, "familia": c.family, "estado": c.state,
         "estado_rotulo": STATE_LABELS.get(c.state, c.state), "motivo": c.reason, "por_contraparte": c.by_counterpart,
         "pares": c.pairs, "indicadores": c.indicators, "titulo": title, "marca": brand, "url": url} for c, title, brand, url in rows]}


EXT, OWN = aliased(CmpVariant), aliased(CmpVariant)
RANK = case({k: v for k, v in matching.DECISION_RANK.items()}, value=CmpPair.decision, else_=0)


def _pairs_query(run, decision="", family="", own_source="", external_source="", q="", queue=False, price=""):
    query = (select(CmpPair, EXT.title, OWN.title).join(EXT, EXT.id == CmpPair.external_variant_id)
             .join(OWN, OWN.id == CmpPair.own_variant_id).where(CmpPair.run_id == run.id))
    if decision: query = query.where(CmpPair.decision == decision)
    if family: query = query.where(CmpPair.family == family)
    if own_source: query = query.where(CmpPair.own_source == own_source)
    if external_source: query = query.where(CmpPair.external_source == external_source)
    if queue: query = query.where(CmpPair.decision == "candidato_a_validar", CmpPair.decision_source == "regra")
    if price == "comparavel": query = query.where(CmpPair.price["comparavel"].as_boolean().is_(True))
    if q:
        like = _ilike(q)
        query = query.where(or_(EXT.title.ilike(like), OWN.title.ilike(like), CmpPair.external_key.ilike(like), CmpPair.own_key.ilike(like)))
    return query


def _pair_row(pair, ext_title, own_title, allowed):
    from app.services.catalog_comparison.metrics import pair_metrics
    return {"analysis_run_id": str(pair.run_id), "metrics": pair_metrics(pair.requirements), "id": str(pair.id), "externo": pair.external_key, "proprio": pair.own_key, "fonte_externa": pair.external_source,
            "empresa": pair.own_source, "familia": pair.family, "decisao": pair.decision,
            "decisao_rotulo": matching.DECISION_LABELS.get(pair.decision, pair.decision), "origem_decisao": pair.decision_source,
            "motivo": pair.reason, "recuperacao": pair.retrieval, "posicao": pair.rank, "titulo_externo": ext_title,
            "titulo_proprio": own_title, "preco": price_out(pair.price, allowed)}


@router.get("/pairs")
def pairs(db: DbSession, auth: CurrentAuth, decision: str = "", family: str = "", own_source: str = "", external_source: str = "",
          q: str = Query("", max_length=120), fila: bool = False, preco: Literal["", "comparavel"] = "", page: int = Query(1, ge=1, le=10000),
          run_id: uuid.UUID | None = None):
    run = _run(db, auth, run_id)
    query = _pairs_query(run, decision, family, own_source, external_source, q, fila, preco)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(query.order_by(RANK.desc(), CmpPair.family, CmpPair.external_key, CmpPair.rank)
                      .offset((page - 1) * PAGE).limit(PAGE)).all()
    allowed = can_see_prices(auth.user)
    return {"total": total, "pagina": page, "por_pagina": PAGE, "itens": [_pair_row(p, et, ot, allowed) for p, et, ot in rows]}


def _variant_out(db, variant, allowed):
    offers = db.scalars(select(CmpOffer).where(CmpOffer.variant_id == variant.id).order_by(CmpOffer.condition)).all()
    observations = db.scalars(select(CmpObservation).where(CmpObservation.variant_id == variant.id)
                              .order_by(CmpObservation.state, CmpObservation.raw_name).limit(120)).all()
    return {"chave": variant.local_key, "fonte": variant.source_code, "titulo": variant.title, "marca": variant.brand,
            "fabricante": variant.manufacturer, "status_fabricante": variant.manufacturer_status, "modelos_candidatos": variant.model_candidates,
            "ean": variant.ean, "status_ean": variant.ean_status, "familia": variant.family, "subtipo": variant.subtype, "papel": variant.role,
            "dominio": variant.domain, "regra_classificacao": variant.classification_rule, "categoria": variant.category, "url": variant.url,
            "sinais": variant.flags, "linha_logica": variant.logical_line, "descricao": (variant.description or "")[:2000],
            "ofertas": [offer_out(o, allowed) for o in offers],
            "observacoes": [{"rotulo": o.raw_name, "valor": o.raw_value[:500], "atributo": o.attribute, "normalizado": o.normalized,
                             "unidade": o.unit, "escopo": o.scope, "estado": o.state, "regra": o.rule, "evidencia": o.evidence}
                            for o in observations]}


@router.get("/pairs/{identifier}")
def pair_detail(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth, run_id: uuid.UUID | None = None):
    published = _run(db, auth, run_id)
    pair = db.get(CmpPair, identifier)
    run = db.get(CmpRun, pair.run_id) if pair else None
    if pair is None or run.organization_id != auth.user.organization_id or run.id != published.id:
        raise HTTPException(404, "Par não encontrado.")
    allowed = can_see_prices(auth.user)
    reviews = db.scalars(select(CmpReview).where(CmpReview.organization_id == auth.user.organization_id,
                                                 CmpReview.external_key == pair.external_key, CmpReview.own_key == pair.own_key)
                         .order_by(CmpReview.created_at.desc())).all()
    return {**_pair_row(pair, None, None, allowed), "requisitos": pair.requirements, "identidade": pair.identity,
            "externo_detalhe": _variant_out(db, db.get(CmpVariant, pair.external_variant_id), allowed),
            "proprio_detalhe": _variant_out(db, db.get(CmpVariant, pair.own_variant_id), allowed),
            "revisoes": [{"decisao": r.decision, "justificativa": r.justification, "em": r.created_at, "substituida": r.superseded}
                         for r in reviews]}


@router.get("/prices")
def prices(db: DbSession, auth: CurrentAuth, run_id: uuid.UUID | None = None):
    run = _run(db, auth, run_id)
    allowed = can_see_prices(auth.user)
    rows = db.scalars(select(CmpPair).where(CmpPair.run_id == run.id, CmpPair.price["comparavel"].as_boolean().is_(True))).all()
    deltas = [float(p.price["delta_pct"]) for p in rows if p.price.get("delta_pct") is not None
              and (allowed or not p.price.get("preco_proprio_oculto"))]
    return {"pares_comparaveis": len(rows), "visiveis": len(deltas), "deltas": sorted(deltas),
            "mensagem": None if rows else "0 pares com preço comparável",
            "bloqueios": (run.counts or {}).get("bloqueios_preco", {})}


# ---------------------------------------------------------------------------------------------- dados a verificar
@router.get("/quality")
def quality(db: DbSession, auth: CurrentAuth, run_id: uuid.UUID | None = None):
    return (_run(db, auth, run_id).counts or {}).get("qualidade", {})


def _issues_query(run, source="", side="", code="", category="", severity="", family="", q=""):
    query = (select(CmpIssue, CmpVariant.title, CmpVariant.url).join(CmpVariant, CmpVariant.id == CmpIssue.variant_id)
             .where(CmpIssue.run_id == run.id))
    if source: query = query.where(CmpIssue.source_code == source)
    if side: query = query.where(CmpIssue.side == side)
    if code: query = query.where(CmpIssue.code == code)
    if category: query = query.where(CmpIssue.category == category)
    if severity: query = query.where(CmpIssue.severity == severity)
    if family: query = query.where(CmpIssue.family == ("" if family == "(pendente)" else family))
    if q: query = query.where(or_(CmpVariant.title.ilike(_ilike(q)), CmpIssue.local_key.ilike(_ilike(q)), CmpIssue.detail.ilike(_ilike(q))))
    return query


SEVERITY_RANK = case({"alta": 0, "media": 1, "baixa": 2}, value=CmpIssue.severity, else_=3)


@router.get("/issues")
def issues(db: DbSession, auth: CurrentAuth, source: str = "", side: Literal["", "externo", "proprio"] = "", code: str = "",
           category: str = "", severity: str = "", family: str = "", q: str = Query("", max_length=120), page: int = Query(1, ge=1, le=10000),
           run_id: uuid.UUID | None = None):
    run = _run(db, auth, run_id)
    query = _issues_query(run, source, side, code, category, severity, family, q)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(query.order_by(SEVERITY_RANK, CmpIssue.code, CmpIssue.local_key).offset((page - 1) * PAGE).limit(PAGE)).all()
    return {"total": total, "pagina": page, "por_pagina": PAGE, "itens": [
        {"chave": i.local_key, "lado": i.side, "fonte": i.source_code, "familia": i.family, "codigo": i.code, "categoria": i.category,
         "severidade": i.severity, "problema": i.label, "detalhe": i.detail, "acao": i.action, "evidencia": i.evidence,
         "titulo": title, "url": url} for i, title, url in rows]}


# ---------------------------------------------------------------------------------------------------- revisão
class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    pair_id: uuid.UUID
    decision: Literal["mesmo_item", "alternativa_validada", "rejeitado"]
    justification: str = Field(min_length=5, max_length=2000)


def _recompute_coverage(db, run, variant_id, direction):
    variant = db.get(CmpVariant, variant_id)
    column = CmpPair.external_variant_id if direction == "externo" else CmpPair.own_variant_id
    pairs = [{"decision": p.decision, "reason": p.reason, "own_source": p.own_source, "external_source": p.external_source}
             for p in db.scalars(select(CmpPair).where(CmpPair.run_id == run.id, column == variant_id)).all()]
    item = SimpleNamespace(flags=variant.flags or {}, family=variant.family, domain=variant.domain)
    counts = run.counts or {}
    if direction == "externo":
        state, reason, counterpart = matching.external_state(item, pairs, set(counts.get("familias_proprias", [])),
                                                             set(counts.get("dominios_foco", [])))
    else:
        state, reason, counterpart = matching.own_state(item, pairs)
    db.execute(update(CmpCoverage).where(CmpCoverage.run_id == run.id, CmpCoverage.variant_id == variant_id)
               .values(state=state, reason=reason, by_counterpart=counterpart))


@router.post("/reviews", dependencies=[Depends(csrf_guard)], status_code=201)
def review(body: ReviewInput, db: DbSession, auth: CurrentAuth):
    require_management(auth.user)
    published = _run(db, auth)
    pair = db.get(CmpPair, body.pair_id)
    run = db.get(CmpRun, pair.run_id) if pair else None
    if pair is None or run.organization_id != auth.user.organization_id or run.id != published.id:
        raise HTTPException(404, "Par não encontrado.")
    db.execute(update(CmpReview).where(CmpReview.organization_id == auth.user.organization_id, CmpReview.external_key == pair.external_key,
                                       CmpReview.own_key == pair.own_key, CmpReview.superseded.is_(False)).values(superseded=True))
    record = CmpReview(organization_id=auth.user.organization_id, external_key=pair.external_key, own_key=pair.own_key,
                       decision=body.decision, justification=body.justification, author_id=auth.user.id, run_id=run.id,
                       pair_snapshot={"decisao_regra": pair.decision, "motivo_regra": pair.reason, "requisitos": pair.requirements,
                                      "snapshots": {k: v["sha256"] for k, v in run.imports.items()},
                                      "versions": (run.counts or {}).get("versoes")},
                       superseded=False)
    db.add(record)
    db.commit()
    return {"id": str(record.id), "decisao": body.decision,
            "observacao": "Decisão registrada; será aplicada no próximo processamento com as mesmas evidências e regras. A análise publicada permanece imutável."}


# ---------------------------------------------------------------------------------------------------- exportações
@router.get("/opportunities")
def opportunities(db: DbSession, auth: CurrentAuth, run_id: uuid.UUID | None = None, family: str = "", external_source: str = ""):
    run = _run(db, auth, run_id)
    query = select(CmpCoverage.family, CmpCoverage.source_code, CmpCoverage.state, func.count()).where(
        CmpCoverage.run_id == run.id, CmpCoverage.direction == "externo",
        CmpCoverage.state.in_(("possivel_lacuna_familia", "possivel_lacuna_configuracao", "sem_candidato", "inconclusivo", "classificacao_pendente")))
    if family: query = query.where(CmpCoverage.family == family)
    if external_source: query = query.where(CmpCoverage.source_code == external_source)
    rows = db.execute(query.group_by(CmpCoverage.family, CmpCoverage.source_code, CmpCoverage.state)).all()
    return {"analysis_run_id": str(run.id), "groups": [{"family": f, "competitor": s, "state": state, "products": n,
        "strategic_relevance": "a_definir", "confirmed_gap": False,
        "next_step": "Conferir classificação, requisitos e alternativas próprias; avaliar parceiro somente após revisão"}
        for f, s, state, n in rows]}


class InvestigationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analysis_run_id: uuid.UUID
    family: str = Field(max_length=80)
    competitor: Literal["eco", "dimensional", "sincevision", "beasensors-asia"]
    assignee_user_id: uuid.UUID | None = None
    due_date: date


@router.post("/investigations", dependencies=[Depends(csrf_guard)], status_code=201)
def investigation(body: InvestigationInput, db: DbSession, auth: CurrentAuth):
    from app.routers.meetings import PlannerItemInput
    from app.services import planner_hub
    run = _run(db, auth, body.analysis_run_id)
    count = db.scalar(select(func.count()).select_from(CmpCoverage).where(CmpCoverage.run_id == run.id,
        CmpCoverage.family == body.family, CmpCoverage.source_code == body.competitor))
    if not count:
        raise HTTPException(404, "Família não encontrada nesta análise")
    payload = PlannerItemInput(type="card", title=f"Investigar {body.family or 'classificação pendente'} — {body.competitor}",
        description=f"Análise {run.id}. {count} registros de catálogo. Possível necessidade, não lacuna homologada. "
                    "Revisar evidências, aplicação e requisitos. Quantidade de SKUs não estima demanda ou receita.",
        date=body.due_date, assignee_user_id=body.assignee_user_id)
    result = planner_hub.create_item(db, auth.user, payload)
    db.commit()
    return {**result, "analysis_run_id": str(run.id)}


# Exportação CSV: contagem antes (recusa acima do teto), leitura em lotes (yield_per) durante o envio e no máximo
# EXPORT_MAX_CONCURRENT downloads simultâneos por usuário. A sessão do banco (dependência com yield) só fecha depois
# que a resposta termina de ser enviada, então a consulta pode rodar dentro do gerador.
EXPORT_MAX_CONCURRENT = 2
EXPORT_SLOT_SECONDS = 900          # vaga esquecida (cliente caiu antes do primeiro byte) se libera sozinha
_EXPORT_SLOTS: dict = {}
_EXPORT_LOCK = threading.Lock()


def export_max_rows():
    """Teto de linhas por exportação CSV (PRM_COMPARISON_EXPORT_MAX_ROWS; padrão 200 mil)."""
    try:
        return max(1, int(os.environ.get("PRM_COMPARISON_EXPORT_MAX_ROWS", "200000")))
    except ValueError:
        return 200_000


def _acquire_export(user_id):
    moment = time.monotonic()
    with _EXPORT_LOCK:
        alive = [t for t in _EXPORT_SLOTS.get(user_id, []) if moment - t < EXPORT_SLOT_SECONDS]
        if len(alive) >= EXPORT_MAX_CONCURRENT:
            _EXPORT_SLOTS[user_id] = alive
            raise HTTPException(429, "Aguarde as exportações em andamento terminarem.")
        alive.append(moment)
        _EXPORT_SLOTS[user_id] = alive
    def release():
        with _EXPORT_LOCK:
            slots = _EXPORT_SLOTS.get(user_id, [])
            if moment in slots:
                slots.remove(moment)
            if not slots:
                _EXPORT_SLOTS.pop(user_id, None)
    return release


def _stream(name, header, rows, release=None):
    """`rows` é chamado só dentro do gerador: a consulta roda em lotes enquanto o arquivo é enviado."""
    def generate():
        try:
            buffer = io.StringIO()
            writer = csv.writer(buffer, delimiter=";")
            buffer.write("﻿")
            writer.writerow(header)
            for row in rows():
                writer.writerow([("'" + v) if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
                if buffer.tell() > 65536:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
            yield buffer.getvalue()
        finally:
            if release:
                release()
    return StreamingResponse(generate(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename={name}", "Cache-Control": "no-store"})


@router.get("/export.csv")
def export_csv(db: DbSession, auth: CurrentAuth, tipo: Literal["pares", "cobertura", "ofertas", "pendencias"] = "pares", decision: str = "",
               family: str = "", own_source: str = "", external_source: str = "", direction: Literal["", "externo", "proprio"] = "",
               source: str = "", state: str = "", q: str = Query("", max_length=120), fila: bool = False,
               side: Literal["", "externo", "proprio"] = "", code: str = "", category: str = "", severity: str = "",
               run_id: uuid.UUID | None = None, grupo: GROUPS = ""):
    run = _run(db, auth, run_id)
    allowed = can_see_prices(auth.user)
    filters = {k: v for k, v in {"tipo": tipo, "decision": decision, "family": family, "own_source": own_source,
        "external_source": external_source, "direction": direction, "source": source, "state": state, "q": q,
        "fila": fila, "side": side, "code": code, "category": category, "severity": severity, "grupo": grupo}.items() if v}
    prefix = [str(run.id), json.dumps(filters, ensure_ascii=False), json.dumps((run.counts or {}).get("versoes", {}))]
    limit = export_max_rows()

    def stream(name, header, query, line):
        total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
        if total > limit:
            raise HTTPException(422, f"Exportação com {total} linhas excede o limite de {limit}; aplique filtros.")
        release = _acquire_export(auth.user.id)
        def rows():
            # limit() repete o teto mesmo que os dados mudem entre a contagem e o envio.
            for record in db.execute(query.limit(limit).execution_options(yield_per=1000)):
                yield [*prefix, *line(record)]
        return _stream(name, ["analysis_run_id", "filtros", "versoes", *header], rows, release)

    if tipo == "pendencias":
        return stream("comparador-dados-a-verificar.csv", ["id", "titulo", "lado", "fonte", "familia", "codigo", "categoria",
                                                             "severidade", "problema", "detalhe", "acao"],
                       _issues_query(run, source, side, code, category, severity, family, q)
                       .order_by(SEVERITY_RANK, CmpIssue.code, CmpIssue.local_key),
                       lambda r: [r[0].local_key, r[1], r[0].side, r[0].source_code, r[0].family, r[0].code, r[0].category,
                                  r[0].severity, r[0].label, r[0].detail, r[0].action])
    if tipo == "pares":
        def pair_line(record):
            p, et, ot = record
            price = price_out(p.price, allowed)
            return [p.external_key, et, p.own_key, ot, p.family, p.decision, p.decision_source, p.reason, ",".join(p.retrieval),
                    "sim" if price.get("comparavel") else "não", ",".join(price.get("bloqueios", [])),
                    "oculto" if price.get("oculto") else (price.get("delta_pct") or "")]
        return stream("comparador-pares.csv", ["externo", "titulo_externo", "proprio", "titulo_proprio", "familia", "decisao",
                                                "origem", "motivo", "recuperacao", "preco_comparavel", "bloqueios", "diferenca_pct"],
                      _pairs_query(run, decision, family, own_source, external_source, q, fila)
                      .order_by(CmpPair.external_key, CmpPair.rank), pair_line)
    if tipo == "cobertura":
        return stream("comparador-cobertura.csv", ["id", "sentido", "fonte", "titulo", "familia", "estado", "motivo", "por_contraparte"],
                      _coverage_query(run, direction, source, family, state, q, grupo).order_by(CmpCoverage.local_key),
                      lambda r: [r[0].local_key, r[0].direction, r[0].source_code, r[1], r[0].family, r[0].state, r[0].reason,
                                 " ".join(f"{k}={v}" for k, v in (r[0].by_counterpart or {}).items())])
    imports = [uuid.UUID(v["import_id"]) for v in (run.imports or {}).values()]
    query = (select(CmpOffer, CmpVariant.local_key, CmpVariant.source_code).join(CmpVariant, CmpVariant.id == CmpOffer.variant_id)
             .where(CmpOffer.import_id.in_(imports)))
    if source: query = query.where(CmpVariant.source_code == source)
    return stream("comparador-ofertas.csv", ["id", "fonte", "condicao", "preco", "status", "moeda", "disponibilidade", "bloqueios"],
                  query.order_by(CmpVariant.local_key, CmpOffer.condition),
                  lambda r: [r[1], r[2], r[0].condition, "oculto" if r[0].hidden and not allowed else ("" if r[0].price is None else str(r[0].price)),
                             r[0].price_status, r[0].currency or "não confirmada", r[0].availability, ",".join(r[0].blocks)])
