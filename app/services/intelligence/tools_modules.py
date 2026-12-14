"""Ferramentas dos demais módulos do PRM para o PRM Intelligence:

- Radar de Produtos e Web Scraping Comercial
- Digitalização, Lotes de Datasheets e Operações
- Integrações com Lojas (status, histórico de cadastros e remoções)
- Exportações, Pauta Semanal e funções extras do Planner (comentários, revisão de cards, reuniões)

Todas reutilizam os serviços/rotas reais e aplicam as mesmas permissões por cargo.
"""
from __future__ import annotations

import os
import uuid
from typing import Literal

from fastapi import Response
from pydantic import Field
from sqlalchemy import inspect, select

from app.models.intelligence import IntelligenceCalendarLink
from app.services.access import MANAGERS, require_management, run_tenant
from app.services.intelligence.tools import Args, Tool, ToolError, _http, activity_link


# ------------------------------------------------------------------------------------------------ Radar & Scraping

class RadarSearchArgs(Args):
    visao: Literal["resumo", "produtos", "equivalentes", "pesquisas"] = "resumo"
    busca: str = Field(default="", max_length=120)
    nivel_equivalencia: Literal["", "confirmed", "possible", "incompatible"] = ""
    pagina: int = Field(default=1, ge=1, le=200)
    limite: int = Field(default=20, ge=1, le=50)


def radar_tool(ctx, args: RadarSearchArgs):
    from app.routers import product_radar as routes
    if args.visao == "resumo":
        res = _http(lambda: routes.overview(ctx.db, ctx.auth, search_id=None))
        return {**res, "link": "/radar-produtos"}
    if args.visao == "pesquisas":
        res = _http(lambda: routes.searches(ctx.db, ctx.auth, limit=args.limite))
        return {**res, "link": "/radar-produtos"}
    if args.visao == "equivalentes":
        res = _http(lambda: routes.equivalents(
            ctx.db, ctx.auth, level=args.nivel_equivalencia, new_brand=False,
            q=args.busca, page=args.pagina, page_size=min(args.limite, 50), search_id=None,
        ))
        return {**res, "link": "/radar-produtos"}
    res = _http(lambda: routes.products(
        ctx.db, ctx.auth, q=args.busca, comparison_status="", opportunity_status="",
        priority="", search_id=None, page=args.pagina, page_size=min(args.limite, 50),
        novelty_kind="", segment="", order="recent",
    ))
    return {**res, "link": "/radar-produtos"}


class EmptyArgs(Args):
    pass


def scraping_competitors_tool(ctx, args: EmptyArgs):
    from app.routers import commercial_flow as routes
    res = _http(lambda: routes.list_competitors(ctx.db, ctx.auth))
    return {**res, "link": "/concorrentes"}


class CollectScrapingArgs(Args):
    fonte_id: uuid.UUID
    palavra_chave: str = Field(default="", max_length=120)
    max_produtos: int | None = Field(default=None, ge=1, le=60000)


def _collect_preview(ctx, args: CollectScrapingArgs):
    _http(lambda: require_management(ctx.user))
    return f"Iniciar coleta de web scraping da fonte {args.fonte_id}" + (f" (filtro '{args.palavra_chave}')" if args.palavra_chave else " (site inteiro)")


def collect_scraping_tool(ctx, args: CollectScrapingArgs):
    from app.routers import commercial_flow as routes
    body = routes.CollectInput(keyword=args.palavra_chave, max_products=args.max_produtos)
    return _http(lambda: routes.collect(args.fonte_id, body, ctx.db, ctx.auth, ctx.settings))


# ------------------------------------------------------------------------------------------------ Digitalização & Datasheets

class DatasheetBatchesArgs(Args):
    lote_id: str = Field(default="", max_length=64, description="Vazio = listar histórico de lotes; preenchido = detalhe de um lote.")


def datasheet_batches_tool(ctx, args: DatasheetBatchesArgs):
    _http(lambda: require_management(ctx.user))
    from app.services.datasheet_batches import BatchStore
    store = BatchStore(ctx.settings)
    org_id, user_id = str(ctx.user.organization_id), str(ctx.user.id)
    try:
        if args.lote_id.strip():
            return {**store.detail(args.lote_id.strip(), org_id, user_id), "link": "/digitalizacao"}
        return {"itens": store.history(org_id, user_id), "link": "/digitalizacao"}
    except (LookupError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


class StartDatasheetBatchArgs(Args):
    lote_id: str = Field(min_length=3, max_length=64)
    reprocessar_falhas: bool = False


def _start_batch_preview(ctx, args: StartDatasheetBatchArgs):
    _http(lambda: require_management(ctx.user))
    action = "Reprocessar falhas do lote" if args.reprocessar_falhas else "Iniciar geração de datasheets do lote"
    return f"{action} '{args.lote_id}'"


def start_datasheet_batch_tool(ctx, args: StartDatasheetBatchArgs):
    _http(lambda: require_management(ctx.user))
    from dotenv import dotenv_values
    from app.services.datasheet_batches import BatchStore, PROJECT
    store = BatchStore(ctx.settings)
    org_id, user_id = str(ctx.user.organization_id), str(ctx.user.id)
    model = os.environ.get("DATASHEET_MODEL") or dotenv_values(PROJECT / ".env").get("DATASHEET_MODEL", "")
    try:
        store.enqueue(args.lote_id.strip(), org_id, user_id, model=model, retry=args.reprocessar_falhas)
        return {**store.detail(args.lote_id.strip(), org_id, user_id), "link": "/digitalizacao"}
    except (LookupError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


def operations_overview_tool(ctx, args: EmptyArgs):
    from app.routers import operations as routes
    return {**_http(lambda: routes.overview(ctx.auth)), "link": "/operacoes"}


# ------------------------------------------------------------------------------------------------ Lojas & Exportações

def store_status_tool(ctx, args: EmptyArgs):
    from app.routers import store_integrations as routes
    res = _http(lambda: routes.status(ctx.auth, Response()))
    return {**res, "link": "/integracoes/lojas"}


def store_registrations_tool(ctx, args: EmptyArgs):
    from app.routers import store_registration as routes
    res = _http(lambda: routes.history(ctx.auth))
    return {**res, "link": "/cadastro-api"}


def store_removals_tool(ctx, args: EmptyArgs):
    from app.routers import store_file_removal as routes
    res = _http(lambda: routes.history(ctx.auth, ctx.db))
    return {**res, "link": "/remocao-arquivos"}


def exports_tool(ctx, args: EmptyArgs):
    from app.routers import data_exports as routes
    cat = _http(lambda: routes.catalog(ctx.db, ctx.auth, ctx.settings))
    scope = "organization" if ctx.user.role in MANAGERS else "mine"
    jobs = _http(lambda: routes.jobs(ctx.db, ctx.auth, ctx.settings, scope=scope))
    return {"conjuntos_disponiveis": cat.get("datasets", []), "exportacoes": jobs.get("items", [])[:20], "link": "/exportacoes"}


# ------------------------------------------------------------------------------------------------ Pauta Semanal & Planner Extra

def weekly_agenda_tool(ctx, args: EmptyArgs):
    from app.routers import weekly_agenda as routes
    _http(lambda: routes.manager(ctx.auth))
    _http(lambda: routes.ready(ctx.db))
    res = _http(lambda: routes.current(ctx.auth, ctx.db))
    return {**res, "link": "/pauta-semanal"}


class AgendaNoteArgs(Args):
    pauta_id: uuid.UUID
    versao: int = Field(ge=1)
    tipo: Literal["subject", "note", "decision"] = "note"
    texto: str = Field(min_length=1, max_length=3000)


def _agenda_note_preview(ctx, args: AgendaNoteArgs):
    from app.routers import weekly_agenda as routes
    _http(lambda: routes.manager(ctx.auth))
    return f"Adicionar {args.tipo} na Pauta Semanal ({args.pauta_id}): “{args.texto[:200]}”"


def agenda_note_tool(ctx, args: AgendaNoteArgs):
    from app.routers import weekly_agenda as routes
    _http(lambda: routes.manager(ctx.auth))
    _http(lambda: routes.ready(ctx.db))
    body = routes.ManualInput(version=args.versao, kind=args.tipo, text=args.texto)
    return _http(lambda: routes.add_manual(args.pauta_id, body, ctx.auth, ctx.db))


class CommentPlannerArgs(Args):
    atividade_id: uuid.UUID
    comentario: str = Field(min_length=1, max_length=2000)


def _comment_planner_preview(ctx, args: CommentPlannerArgs):
    return f"Comentar no item do Planner ({args.atividade_id}): “{args.comentario[:200]}”"


def comment_planner_tool(ctx, args: CommentPlannerArgs):
    from app.routers import meetings as routes
    body = routes.CommentInput(request_id=uuid.uuid4(), text=args.comentario)
    return _http(lambda: routes.comment(args.atividade_id, body, ctx.auth, ctx.db))


class ReviewCardArgs(Args):
    atividade_id: uuid.UUID
    versao: int = Field(ge=1)
    decisao: Literal["approved", "rejected", "draft"]
    motivo: str = Field(min_length=3, max_length=1000)


def _review_card_preview(ctx, args: ReviewCardArgs):
    _http(lambda: require_management(ctx.user))
    labels = {"approved": "Aprovar", "rejected": "Rejeitar", "draft": "Devolver para rascunho"}
    return f"{labels[args.decisao]} card do Planner ({args.atividade_id}): {args.motivo}"


def review_card_tool(ctx, args: ReviewCardArgs):
    from app.routers import meetings as routes
    _http(lambda: require_management(ctx.user))
    body = routes.ReviewInput(version=args.versao, decision=args.decisao, reason=args.motivo)
    return _http(lambda: routes.decide(args.atividade_id, body, ctx.auth, ctx.db))


class ListMeetingsArgs(Args):
    deslocamento: int = Field(default=0, ge=0, le=200)


def list_prm_meetings_tool(ctx, args: ListMeetingsArgs):
    from app.routers import meetings as routes
    data = _http(lambda: routes.meetings(ctx.auth, ctx.db, offset=args.deslocamento))
    items = data.get("items", [])
    links = {}
    if items and inspect(ctx.db.connection()).has_table("intelligence_calendar_links"):
        mids = [uuid.UUID(m["id"]) for m in items]
        for row in ctx.db.scalars(select(IntelligenceCalendarLink).where(
                IntelligenceCalendarLink.user_id == ctx.user.id,
                IntelligenceCalendarLink.meeting_id.in_(mids))):
            links[str(row.meeting_id)] = {
                "outlook_status": row.sync_status,
                "outlook_link": row.external_web_link or None,
                "teams_link": row.teams_join_url or None,
            }
    for m in items:
        m["sincronizacao_outlook"] = links.get(m["id"])
        m["link"] = f"/planner?view=reunioes&meeting={m['id']}"
    return {"reunioes": items[:30], "total": len(items)}


def module_tools() -> list[Tool]:
    return [
        Tool("consultar_radar_produtos", "Consulta resumo, pesquisas, produtos descobertos e equivalências do Radar de Produtos.",
             RadarSearchArgs, "read", radar_tool, "Consultando Radar de Produtos"),
        Tool("consultar_concorrentes_scraping", "Lista fontes de concorrentes e fornecedores configuradas para web scraping.",
             EmptyArgs, "read", scraping_competitors_tool, "Consultando fontes de scraping"),
        Tool("iniciar_coleta_scraping", "Enfileira coleta de web scraping público de um concorrente/fornecedor no worker do Radar (gestores).",
             CollectScrapingArgs, "write", collect_scraping_tool, "Preparando coleta de scraping", _collect_preview, always_confirm=True),
        Tool("consultar_lotes_datasheets", "Consulta histórico ou detalhes de lotes da geração automática de datasheets (gestores).",
             DatasheetBatchesArgs, "read", datasheet_batches_tool, "Consultando lotes de datasheets"),
        Tool("iniciar_lote_datasheets", "Enfileira geração ou reprocessamento de lote de datasheets existente (gestores).",
             StartDatasheetBatchArgs, "write", start_datasheet_batch_tool, "Preparando geração de datasheets", _start_batch_preview, always_confirm=True),
        Tool("consultar_operacoes_digitalizacao", "Resumo das execuções de digitalização da organização (gestores).",
             EmptyArgs, "read", operations_overview_tool, "Consultando operações de digitalização"),
        Tool("consultar_status_lojas", "Status configurado das integrações com WooCommerce/WordPress (Portwell, Choice, SAG) — sem credenciais (gestores).",
             EmptyArgs, "read", store_status_tool, "Consultando status das lojas"),
        Tool("consultar_cadastros_lojas", "Histórico de envios de cadastro via API nas lojas (gestores).",
             EmptyArgs, "read", store_registrations_tool, "Consultando cadastros nas lojas"),
        Tool("consultar_remocoes_lojas", "Histórico de jobs de remoção de arquivos nas lojas (gestores).",
             EmptyArgs, "read", store_removals_tool, "Consultando remoções nas lojas"),
        Tool("consultar_exportacoes", "Lista conjuntos disponíveis para exportação e trabalhos recentes de exportação.",
             EmptyArgs, "read", exports_tool, "Consultando exportações"),
        Tool("consultar_pauta_semanal", "Consulta a Pauta Semanal de Desenvolvimento da semana atual (gestores).",
             EmptyArgs, "read", weekly_agenda_tool, "Consultando Pauta Semanal"),
        Tool("adicionar_anotacao_pauta", "Adiciona assunto, nota ou decisão na Pauta Semanal (gestores).",
             AgendaNoteArgs, "write", agenda_note_tool, "Preparando anotação na pauta", _agenda_note_preview),
        Tool("comentar_tarefa_planner", "Registra um comentário auditado numa tarefa ou card do Planner.",
             CommentPlannerArgs, "write", comment_planner_tool, "Preparando comentário no Planner", _comment_planner_preview),
        Tool("revisar_card_planner", "Aprova, rejeita ou devolve um card em revisão no Planner (gestores).",
             ReviewCardArgs, "write", review_card_tool, "Preparando revisão de card", _review_card_preview, always_confirm=True),
        Tool("consultar_reunioes_prm", "Lista reuniões registradas no PRM com status de sincronização Outlook/Teams.",
             ListMeetingsArgs, "read", list_prm_meetings_tool, "Consultando reuniões do PRM"),
    ]
