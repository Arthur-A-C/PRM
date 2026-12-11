"""Ferramentas do PRM Intelligence.

Regras comuns a todas as ferramentas:

- A identidade vem sempre da sessão (``ToolContext.auth``); nenhuma ferramenta aceita "usuário atual" como parâmetro.
- Os argumentos são validados por um modelo Pydantic fechado (``extra="forbid"``) antes de qualquer acesso ao banco.
- A execução reutiliza as rotas/serviços já usados pelas telas (``app.routers.suppliers``, ``app.routers.meetings``,
  ``app.services.planner_hub``). Assim permissões (vendedor só vê o que é dele), validações, auditoria existente
  (histórico do fornecedor, auditoria do Planner) e follow-ups automáticos continuam idênticos aos da interface.
- Nenhuma ferramenta executa SQL livre: só consultas fixas, sempre filtradas pela organização do funcionário.
- ``risk="write"`` altera dados do PRM e passa pela política de confirmação do ``engine``; ``preview`` monta o
  texto do cartão de confirmação e já verifica o acesso (um pedido sem permissão é recusado antes de virar cartão).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date as Day, datetime, time as Time, timedelta, timezone
from typing import Callable, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.services.access import MANAGERS

ZONE = ZoneInfo("America/Sao_Paulo")


class ToolError(Exception):
    """Falha esperada (dado inexistente, sem permissão, regra de negócio): vira resultado de erro para a IA."""


@dataclass
class ToolContext:
    db: object
    auth: object
    settings: object
    conversation_id: object = None

    @property
    def user(self):
        return self.auth.user


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args: type[Args]
    risk: Literal["read", "write", "external"]  # external = sai da empresa (e-mail, convite): confirmação sempre
    run: Callable[[ToolContext, Args], dict]
    status: str
    preview: Callable[[ToolContext, Args], str] | None = None

    def schema(self) -> dict:
        return _clean(self.args.model_json_schema())

    def parse(self, raw) -> Args:
        if not isinstance(raw, dict):
            raise ToolError("Parâmetros inválidos: era esperado um objeto JSON.")
        try:
            return self.args.model_validate(raw)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'parâmetros'}: {e['msg']}" for e in exc.errors()[:6])
            raise ToolError(f"Parâmetros inválidos — {problems}") from exc


def _clean(schema):
    """Schema JSON enxuto para o modelo: sem títulos gerados e sem propriedades extras."""
    if isinstance(schema, dict):
        out = {k: _clean(v) for k, v in schema.items() if k != "title"}
        if out.get("type") == "object" and "properties" in out:
            out["additionalProperties"] = False
        return out
    if isinstance(schema, list):
        return [_clean(v) for v in schema]
    return schema


# ------------------------------------------------------------------------------------------------ utilidades

def _http(call):
    """Executa uma rota/serviço existente e traduz o erro HTTP para ToolError (sem expor detalhes internos)."""
    try:
        return call()
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else (exc.detail or {}).get("message") if isinstance(exc.detail, dict) else None
        raise ToolError(detail or f"Operação recusada pelo PRM (código {exc.status_code}).") from exc
    except ValidationError as exc:
        raise ToolError("Dados recusados pela validação do PRM: " + "; ".join(e["msg"] for e in exc.errors()[:4])) from exc


def supplier_link(identifier):
    return f"/fornecedores?fornecedor={identifier}"


def activity_link(identifier):
    return f"/planner?activity={identifier}"


def _users(ctx):
    from app.models import User
    rows = ctx.db.scalars(select(User).where(User.organization_id == ctx.user.organization_id))
    return {str(u.id): u for u in rows}


def _name(users, identifier):
    user = users.get(str(identifier)) if identifier else None
    return user.name if user else None


def _local_bounds(start: Day, end: Day):
    """[início do dia ``start``, fim do dia ``end``] no fuso de Brasília, em UTC."""
    lower = datetime.combine(start, Time.min, ZONE).astimezone(timezone.utc)
    upper = datetime.combine(end + timedelta(days=1), Time.min, ZONE).astimezone(timezone.utc)
    return lower, upper


def _when(value):
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZONE).strftime("%d/%m/%Y %H:%M")


def _today():
    return datetime.now(ZONE).date()


def _supplier_config():
    from app.services import suppliers as service
    return service.STAGES, service.SCORES


def _scope_supplier(ctx, identifier):
    from app.services import suppliers as service
    return _http(lambda: service.scope(ctx.db, ctx.user, identifier))


EVENT_LABELS = {
    "supplier_created": "Fornecedor criado", "supplier_updated": "Ficha atualizada", "stage_changed": "Etapa alterada",
    "score_changed": "Score alterado", "responsible_changed": "Responsável alterado", "interaction_created": "Interação registrada",
    "document_uploaded": "Documento adicionado", "document_updated": "Documento organizado", "contact_created": "Contato adicionado",
    "contact_updated": "Contato atualizado", "task_created": "Tarefa do fornecedor criada", "task_updated": "Tarefa do fornecedor atualizada",
    "task_completed": "Tarefa do fornecedor concluída", "next_action_changed": "Próxima ação atualizada",
    "meeting_scheduled": "Reunião agendada", "planner_task_created": "Tarefa criada no Planner", "planner_card_created": "Card criado no Planner",
    "supplier_archived": "Fornecedor arquivado", "supplier_restored": "Fornecedor restaurado", "analysis_updated": "Avaliação atualizada",
    "supplier_approved": "Aprovado para a Base ativa", "supplier_imported": "Importado por planilha", "commercial_updated": "Ficha comercial atualizada",
    "ai_fields_applied": "Dados cadastrais atualizados com auxílio de IA", "supplier_created_ai": "Fornecedor cadastrado com auxílio de IA",
}


def _event_detail(event, data, stages, scores, users):
    data = data or {}
    if "before" in data and "after" in data:
        labels = stages if event == "stage_changed" else scores if event == "score_changed" else {k: u.name for k, u in users.items()}
        return f"{labels.get(data['before'], data['before'])} → {labels.get(data['after'], data['after'])}"
    parts = [data.get("type"), data.get("summary") or data.get("title") or data.get("name") or data.get("next_action") or data.get("reason"),
             data.get("description"), data.get("next_step") and f"Próximo passo: {data['next_step']}"]
    return " · ".join(str(p) for p in parts if p)[:600]


# ------------------------------------------------------------------------------------------------ fornecedores

class SearchSuppliers(Args):
    texto: str = Field(default="", max_length=120, description="Parte do nome ou CNPJ do fornecedor. Vazio = todos.")
    score: Literal["quente", "morno", "frio", "congelando"] | None = None
    etapa: str | None = Field(default=None, max_length=50, description="Código da etapa do funil (ver descrição da ferramenta).")
    fonte: str | None = Field(default=None, max_length=200, description="Fonte / evento de origem do contato, ex.: SPS, Computex 2025, Pesquisa.")
    responsavel_id: uuid.UUID | None = Field(default=None, description="Só fornecedores deste responsável (id de listar_funcionarios).")
    sem_proxima_acao: bool = Field(default=False, description="Só fornecedores sem próxima ação definida.")
    proxima_acao_vencida: bool = Field(default=False, description="Só fornecedores com a próxima ação vencida (sem retorno no prazo).")
    arquivados: bool = Field(default=False, description="true = procurar entre os arquivados.")
    limite: int = Field(default=20, ge=1, le=50)


def search_suppliers(ctx, args: SearchSuppliers):
    from app.routers import suppliers as routes
    stages, scores = _supplier_config()
    if args.etapa and args.etapa not in stages:
        raise ToolError("Etapa inexistente. Use um dos códigos: " + ", ".join(stages))
    data = _http(lambda: routes.listing(db=ctx.db, auth=ctx.auth, q=args.texto, responsible_user_id=args.responsavel_id,
                                        stage=args.etapa or "", score=args.score or "", category="", city="", uf="",
                                        archive_status="archived" if args.arquivados else "active", country_code="", region="",
                                        bu="", importance="", relationship_status="", classification="", source_event=args.fonte or ""))
    today = _today().isoformat()
    rows = data["items"]
    if args.sem_proxima_acao:
        rows = [r for r in rows if not (r["data"] or {}).get("next_action")]
    if args.proxima_acao_vencida:
        rows = [r for r in rows if (r["data"] or {}).get("next_action_date") and r["data"]["next_action_date"] < today]
    users = _users(ctx)
    items = []
    for r in rows[:args.limite]:
        d, c = r["data"] or {}, (r["data"] or {}).get("commercial") or {}
        items.append({"id": r["id"], "nome": r["name"], "etapa": stages.get(r["stage"], r["stage"]), "score": scores.get(r["score"], r["score"]),
                      "responsavel": _name(users, r["responsible_user_id"]), "proxima_acao": d.get("next_action") or None,
                      "data_proxima_acao": d.get("next_action_date") or None, "ultima_interacao": d.get("last_interaction"),
                      "fonte": c.get("source_event") or None, "pais": c.get("country_code") or None, "link": supplier_link(r["id"])})
    return {"total_encontrado": len(rows), "exibidos": len(items), "fornecedores": items}


class SupplierRef(Args):
    fornecedor_id: uuid.UUID = Field(description="Id do fornecedor (obtido em buscar_fornecedores).")


def supplier_detail(ctx, args: SupplierRef):
    from app.routers import suppliers as routes
    stages, scores = _supplier_config()
    d = _http(lambda: routes.detail(args.fornecedor_id, ctx.db, ctx.auth))
    users = _users(ctx)
    data, c = d["data"] or {}, (d["data"] or {}).get("commercial") or {}
    share = getattr(ctx.settings, "intelligence_share_contact_details", False)
    contacts = []
    for x in d["contacts"][:15]:
        cd = x["data"] or {}
        contact = {"nome": cd.get("name"), "cargo": cd.get("role") or cd.get("position"), "principal": bool(cd.get("is_primary"))}
        if share:
            contact.update(email=cd.get("email") or None, telefone=cd.get("phone") or None, whatsapp=cd.get("whatsapp") or None)
        contacts.append(contact)
    open_tasks = [{"titulo": (t["data"] or {}).get("title"), "prazo": (t["data"] or {}).get("due_date"), "responsavel": _name(users, t.get("assignee_user_id"))}
                  for t in d["tasks"] if (t["data"] or {}).get("status") != "concluida"][:10]
    planner = [{"id": p["id"], "titulo": p["title"], "situacao": p["status"], "prazo": p["due_date"], "responsavel": _name(users, p["assignee_user_id"]),
                "link": activity_link(p["id"])} for p in d.get("planner_tasks", [])[:10]]
    history = [{"quando": h["created_at"][:16].replace("T", " "), "evento": EVENT_LABELS.get(h.get("event"), h.get("event")),
                "por": _name(users, h.get("actor_id")), "detalhe": _event_detail(h.get("event"), h.get("data"), stages, scores, users)}
               for h in d["history"][:10]]
    return {"id": d["id"], "nome": d["name"], "etapa": stages.get(d["stage"], d["stage"]), "score": scores.get(d["score"], d["score"]),
            "responsavel": _name(users, d["responsible_user_id"]), "arquivado": bool(d.get("archived_at")),
            "categoria": data.get("category") or data.get("segment") or None, "cidade": data.get("city") or None, "uf": data.get("uf") or None,
            "site": data.get("website") or None, "proxima_acao": data.get("next_action") or None, "data_proxima_acao": data.get("next_action_date") or None,
            "ultima_interacao": data.get("last_interaction"),
            "ficha_comercial": {k: v for k, v in {"pais": c.get("country_code"), "regiao": c.get("region"), "bu": c.get("target_bus"),
                                                    "fonte_evento": c.get("source_event"), "classificacao": c.get("classification"),
                                                    "grau_importancia": c.get("importance"), "status_relacionamento": c.get("relationship_status"),
                                                    "fase": c.get("phase"), "proximas_acoes": c.get("next_actions")}.items() if v not in (None, "", [])},
            "contatos": contacts, "dados_de_contato_omitidos": not share,
            "documentos": [{"categoria": (x["data"] or {}).get("category"), "validade": (x["data"] or {}).get("valid_until")} for x in d["documents"][:20]],
            "tarefas_do_fornecedor_abertas": open_tasks, "itens_no_planner": planner, "historico_recente": history, "link": supplier_link(d["id"])}


class InteractionsArgs(SupplierRef):
    limite: int = Field(default=20, ge=1, le=60)
    somente_interacoes: bool = Field(default=False, description="true = só interações registradas (ligações, e-mails, reuniões...); false = todo o histórico.")


def supplier_interactions(ctx, args: InteractionsArgs):
    from app.routers import suppliers as routes
    stages, scores = _supplier_config()
    d = _http(lambda: routes.detail(args.fornecedor_id, ctx.db, ctx.auth))
    users = _users(ctx)
    rows = [h for h in d["history"] if not args.somente_interacoes or h.get("event") == "interaction_created"]
    return {"fornecedor": d["name"], "link": supplier_link(d["id"]), "total": len(rows),
            "historico": [{"quando": h["created_at"][:16].replace("T", " "), "evento": EVENT_LABELS.get(h.get("event"), h.get("event")),
                           "por": _name(users, h.get("actor_id")), "detalhe": _event_detail(h.get("event"), h.get("data"), stages, scores, users)}
                          for h in rows[:args.limite]]}


class ScoreArgs(SupplierRef):
    score: Literal["quente", "morno", "frio", "congelando"]


def _score_preview(ctx, args: ScoreArgs):
    _, scores = _supplier_config()
    supplier = _scope_supplier(ctx, args.fornecedor_id)
    if supplier.score == args.score:
        raise ToolError(f"O score de {supplier.name} já é {scores[args.score]}; nada a alterar.")
    return f"Alterar o score de {supplier.name}: {scores.get(supplier.score, supplier.score)} → {scores[args.score]}"


def change_score(ctx, args: ScoreArgs):
    from app.routers import suppliers as routes
    _, scores = _supplier_config()
    before = _scope_supplier(ctx, args.fornecedor_id).score
    row = _http(lambda: routes.quick_update(args.fornecedor_id, routes.QuickUpdate(score=args.score), ctx.db, ctx.auth))
    return {"fornecedor": row["name"], "score_anterior": scores.get(before, before), "score_novo": scores[row["score"]],
            "link": supplier_link(row["id"])}


INTERACTION_TYPES = Literal["Ligação", "E-mail", "WhatsApp", "Reunião", "Interno", "Documento recebido", "Documento enviado", "Negociação", "Outro"]


class InteractionArgs(SupplierRef):
    tipo: INTERACTION_TYPES = "Interno"
    resumo: str = Field(min_length=1, max_length=500, description="Resumo objetivo do que foi tratado, nas palavras do funcionário.")
    descricao: str = Field(default="", max_length=4000)
    proximo_passo: str = Field(default="", max_length=500)


def _interaction_preview(ctx, args: InteractionArgs):
    supplier = _scope_supplier(ctx, args.fornecedor_id)
    return f"Registrar interação ({args.tipo}) com {supplier.name}: “{args.resumo}”" + (f" · Próximo passo: {args.proximo_passo}" if args.proximo_passo else "")


def register_interaction(ctx, args: InteractionArgs):
    from app.routers import suppliers as routes
    supplier = _scope_supplier(ctx, args.fornecedor_id)
    body = routes.InteractionInput(type=args.tipo, summary=args.resumo, description=args.descricao, next_step=args.proximo_passo)
    _http(lambda: routes.interaction(args.fornecedor_id, body, ctx.db, ctx.auth))
    return {"fornecedor": supplier.name, "tipo": args.tipo, "resumo": args.resumo, "link": supplier_link(supplier.id)}


# ------------------------------------------------------------------------------------------------ Planner

class CreateTaskArgs(Args):
    titulo: str = Field(min_length=3, max_length=240)
    descricao: str = Field(default="", max_length=4000)
    prazo: Day | None = Field(default=None, description="Data do prazo (AAAA-MM-DD). Calcule a partir da data de hoje informada no contexto.")
    horario: Time | None = Field(default=None, description="Horário HH:MM, só se o funcionário pediu um horário. Exige prazo.")
    sem_prazo: bool = Field(default=False, description="true só se o funcionário disse explicitamente que não há prazo.")
    prioridade: Literal["baixa", "normal", "alta"] = "normal"
    responsavel_id: uuid.UUID | None = Field(default=None, description="Vazio = o próprio funcionário. Só gestores atribuem a outra pessoa.")
    fornecedor_id: uuid.UUID | None = Field(default=None, description="Fornecedor relacionado, quando houver.")


def _task_preview(ctx, args: CreateTaskArgs):
    from app.services.planner_hub import eligible_assignee
    if not args.prazo and not args.sem_prazo:
        raise ToolError("Falta o prazo: pergunte a data ao funcionário (ou se a tarefa é sem prazo).")
    if args.horario and not args.prazo:
        raise ToolError("Horário exige uma data de prazo.")
    person = _http(lambda: eligible_assignee(ctx.db, ctx.user, args.responsavel_id))
    supplier = _scope_supplier(ctx, args.fornecedor_id) if args.fornecedor_id else None
    when = (args.prazo.strftime("%d/%m/%Y") + (f" às {args.horario.strftime('%H:%M')}" if args.horario else "")) if args.prazo else "sem prazo"
    return (f"Criar tarefa no Planner “{args.titulo}” para {person.name}, prazo {when}, prioridade {args.prioridade}"
            + (f", ligada ao fornecedor {supplier.name}" if supplier else ""))


def create_task(ctx, args: CreateTaskArgs):
    from app.routers import meetings as routes
    _task_preview(ctx, args)  # mesmas validações da prévia, também na execução
    payload = _http(lambda: routes.PlannerItemInput(type="task", title=args.titulo, description=args.descricao, assignee_user_id=args.responsavel_id,
                                                    supplier_id=args.fornecedor_id, priority=args.prioridade, date=args.prazo, time=args.horario,
                                                    no_deadline_accepted=args.sem_prazo and not args.prazo,
                                                    origin="supplier" if args.fornecedor_id else "planner"))
    result = _http(lambda: routes.create_item(payload, ctx.auth, ctx.db))
    identifier = result.get("activity_id") or result.get("id")
    return {"tarefa": args.titulo, "prazo": args.prazo.isoformat() if args.prazo else None, "id": identifier,
            "link": activity_link(identifier) if identifier else "/planner"}


class TasksArgs(Args):
    situacao: Literal["abertas", "vencidas", "concluidas", "todas"] = "abertas"
    somente_minhas: bool = Field(default=True, description="true = só itens atribuídos ao funcionário logado.")
    responsavel_id: uuid.UUID | None = Field(default=None, description="Gestores: itens de outro funcionário (id de listar_funcionarios).")
    de: Day | None = Field(default=None, description="Início do período (padrão: 30 dias atrás).")
    ate: Day | None = Field(default=None, description="Fim do período (padrão: 30 dias à frente).")
    incluir_reunioes: bool = True
    limite: int = Field(default=30, ge=1, le=100)


def list_tasks(ctx, args: TasksArgs):
    from app.services import planner_hub
    today = _today()
    start, end = args.de or today - timedelta(days=30), args.ate or today + timedelta(days=30)
    if end < start:
        raise ToolError("O fim do período é anterior ao início.")
    if (end - start).days > 186:
        raise ToolError("Período longo demais; use no máximo 6 meses.")
    if args.responsavel_id and str(args.responsavel_id) != str(ctx.user.id) and ctx.user.role not in MANAGERS:
        raise ToolError("Seu cargo permite consultar somente os seus próprios itens do Planner.")
    target = str(args.responsavel_id) if args.responsavel_id else (str(ctx.user.id) if args.somente_minhas else None)
    items = planner_hub.feed(ctx.db, ctx.user, start, end + timedelta(days=1))["items"]
    if target:
        items = [i for i in items if i.get("assignee_user_id") == target]
    if not args.incluir_reunioes:
        items = [i for i in items if i["type"] != "meeting"]
    closed = {"done", "cancelled"}
    if args.situacao == "abertas":
        items = [i for i in items if i["status"] not in closed]
    elif args.situacao == "vencidas":
        items = [i for i in items if i.get("overdue") and i["status"] not in closed]
    elif args.situacao == "concluidas":
        items = [i for i in items if i["status"] == "done"]
    users = _users(ctx)
    kinds = {"task": "Tarefa", "card": "Card", "meeting": "Reunião", "followup": "Follow-up de fornecedor"}
    out = [{"id": i.get("activity_id") or i.get("id"),
            "origem": "planner" if i.get("activity_id") else ("fornecedor" if i.get("source") == "supplier_task" else i.get("source")),
            "tipo": kinds.get(i["type"], i["type"]), "titulo": i["title"], "data": i.get("date"), "inicio": i.get("start"),
            "situacao": i["status"], "vencida": bool(i.get("overdue")), "prioridade": i.get("priority"),
            "responsavel": _name(users, i.get("assignee_user_id")), "fornecedor": i.get("supplier_name"),
            "link": activity_link(i["activity_id"]) if i.get("activity_id") else (supplier_link(i["supplier_id"]) if i.get("supplier_id") else "/planner")}
           for i in items[:args.limite]]
    return {"periodo": [start.isoformat(), end.isoformat()], "total": len(items), "exibidos": len(out), "itens": out}


# ------------------------------------------------------------------------------------------------ atualizar e concluir tarefas

STATUS_LABELS = {"todo": "a fazer", "in_progress": "em andamento", "waiting_external": "aguardando terceiros", "blocked": "bloqueada",
                 "done": "concluída", "cancelled": "cancelada"}


def _activity(ctx, identifier, lock=False):
    from app.services.meeting_activities import get_activity
    activity = _http(lambda: get_activity(ctx.db, ctx.user, identifier, lock=lock))
    if (activity.details or {}).get("simulation"):
        raise ToolError("Este item é um exemplo de teste e não pode ser alterado.")
    return activity


class UpdateTaskArgs(Args):
    tarefa_id: uuid.UUID = Field(description="Id da tarefa do Planner (campo id de consultar_tarefas, com origem planner).")
    titulo: str | None = Field(default=None, min_length=3, max_length=240)
    descricao: str | None = Field(default=None, max_length=4000)
    prazo: Day | None = Field(default=None, description="Novo prazo (AAAA-MM-DD).")
    horario: Time | None = Field(default=None, description="Novo horário HH:MM; exige prazo.")
    prioridade: Literal["baixa", "normal", "alta"] | None = None
    situacao: Literal["todo", "in_progress", "waiting_external", "blocked", "done", "cancelled"] | None = Field(
        default=None, description="todo=a fazer, in_progress=em andamento, waiting_external=aguardando terceiros, blocked=bloqueada, "
                                  "done=concluída, cancelled=cancelada.")
    responsavel_id: uuid.UUID | None = Field(default=None, description="Novo responsável (só gestores atribuem a outra pessoa).")
    motivo: str = Field(default="Alteração pedida ao PRM Intelligence", min_length=3, max_length=500)


def _task_changes(args, activity):
    changes = {}
    if args.titulo is not None and args.titulo != activity.title:
        changes["title"] = args.titulo
    if args.descricao is not None and args.descricao != activity.description:
        changes["description"] = args.descricao
    if args.horario and not args.prazo:
        raise ToolError("Horário exige uma data de prazo.")
    if args.prazo:
        if args.horario:
            changes.update(due_at=datetime.combine(args.prazo, args.horario, ZONE), due_date=None)
        else:
            changes.update(due_date=args.prazo, due_at=None, end_at=None)
    if args.prioridade and args.prioridade != (activity.details or {}).get("priority"):
        changes["priority"] = args.prioridade
    if args.situacao and args.situacao != activity.status:
        changes["status"] = args.situacao
    if args.responsavel_id and args.responsavel_id != activity.assignee_user_id:
        changes["assignee_user_id"] = args.responsavel_id
    if not changes:
        raise ToolError("Nada a alterar: a tarefa já está assim.")
    return changes


def _describe_changes(ctx, activity, changes):
    users = _users(ctx)
    parts = []
    for key, value in changes.items():
        if key == "title":
            parts.append(f"título → “{value}”")
        elif key == "description":
            parts.append("descrição atualizada")
        elif key == "due_date" and value:
            parts.append("prazo → " + value.strftime("%d/%m/%Y"))
        elif key == "due_at" and value:
            parts.append("prazo → " + value.strftime("%d/%m/%Y %H:%M"))
        elif key == "priority":
            parts.append(f"prioridade → {value}")
        elif key == "status":
            parts.append(f"situação: {STATUS_LABELS.get(activity.status, activity.status)} → {STATUS_LABELS.get(value, value)}")
        elif key == "assignee_user_id":
            parts.append(f"responsável → {_name(users, value) or 'desconhecido'}")
    return f"Atualizar a tarefa “{activity.title}”: " + "; ".join(parts)


def _update_preview(ctx, args):
    activity = _activity(ctx, args.tarefa_id)
    return _describe_changes(ctx, activity, _task_changes(args, activity))


def _edit_activity(ctx, identifier, changes, reason):
    from app.routers import meetings as routes
    activity = _activity(ctx, identifier)
    payload = _http(lambda: routes.EditInput(version=activity.version, reason=reason, **changes))
    return _http(lambda: routes.edit(identifier, payload, ctx.auth, ctx.db))


def update_task(ctx, args):
    activity = _activity(ctx, args.tarefa_id)
    row = _edit_activity(ctx, args.tarefa_id, _task_changes(args, activity), args.motivo)
    return {"tarefa": row["title"], "situacao": STATUS_LABELS.get(row["status"], row["status"]),
            "prazo": row.get("due_date") or row.get("due_at"), "link": activity_link(row["id"])}


class CompleteTaskArgs(Args):
    tarefa_id: uuid.UUID = Field(description="Id da tarefa (campo id de consultar_tarefas).")
    origem: Literal["planner", "fornecedor"] = Field(default="planner", description="Campo origem de consultar_tarefas.")


def _supplier_task(ctx, identifier):
    from app.models.suppliers import SupplierTask
    task = ctx.db.scalar(select(SupplierTask).where(SupplierTask.id == identifier, SupplierTask.organization_id == ctx.user.organization_id))
    if task is None:
        raise ToolError("Tarefa de fornecedor não encontrada.")
    supplier = _scope_supplier(ctx, task.supplier_id)  # mesma visibilidade do fornecedor
    return task, supplier


def _complete_preview(ctx, args):
    if args.origem == "fornecedor":
        task, supplier = _supplier_task(ctx, args.tarefa_id)
        if (task.data or {}).get("status") == "concluida":
            raise ToolError("Esta tarefa já está concluída.")
        return f"Concluir a tarefa “{(task.data or {}).get('title')}” do fornecedor {supplier.name}"
    activity = _activity(ctx, args.tarefa_id)
    if activity.status == "done":
        raise ToolError("Esta tarefa já está concluída.")
    return f"Concluir a tarefa “{activity.title}”"


def complete_task(ctx, args):
    _complete_preview(ctx, args)
    if args.origem == "fornecedor":
        from app.routers import suppliers as routes
        task, supplier = _supplier_task(ctx, args.tarefa_id)
        data = task.data or {}
        body = _http(lambda: routes.TaskInput(title=data.get("title") or "Tarefa", description=data.get("description") or "",
                                              assignee_user_id=task.assignee_user_id, due_date=data.get("due_date") or None,
                                              priority=data.get("priority") or "normal", status="concluida"))
        _http(lambda: routes.task(supplier.id, body, ctx.db, ctx.auth, task.id))
        return {"tarefa": data.get("title"), "situacao": "concluída", "fornecedor": supplier.name, "link": supplier_link(supplier.id)}
    row = _edit_activity(ctx, args.tarefa_id, {"status": "done"}, "Concluída pelo PRM Intelligence")
    return {"tarefa": row["title"], "situacao": "concluída", "link": activity_link(row["id"])}


# ------------------------------------------------------------------------------------------------ produtos e catálogos

class ProductSearchArgs(Args):
    texto: str = Field(default="", max_length=200, description="Palavras do produto: código, modelo, marca, família ou descrição (até 8 palavras).")
    origem: Literal["todas", "nossa_base", "concorrencia"] = "todas"
    fonte: str = Field(default="", max_length=60, description="Código de uma fonte específica (ver consultar_catalogo).")
    pagina: int = Field(default=1, ge=1, le=500)
    limite: int = Field(default=15, ge=1, le=40)


def _prices(ctx, item):
    out = []
    for p in ((item.get("commercial") or {}).get("prices") or [])[:4]:
        if not isinstance(p, dict) or not p.get("amount"):
            continue
        if p.get("visibility") == "internal_only" and ctx.user.role not in MANAGERS:
            continue  # mesma regra da tela de Catálogos
        out.append(f"{p.get('kind') or 'preço'}: R$ {p['amount']}")
    return "; ".join(out) or None


def search_products(ctx, args):
    from app.services.refined_catalog_database import list_refined_items
    data = list_refined_items(ctx.db, ctx.user.organization_id, source=args.fonte, search=args.texto, page=args.pagina, internal=False,
                              source_group={"nossa_base": "internal", "concorrencia": "competitor"}.get(args.origem, ""))
    if data is None:
        return {"total": 0, "produtos": [], "observacao": "Não há base de catálogos publicada nesta organização."}
    sources = data["sources"]
    items = [{"id": i["item_id"], "nome": i.get("title_display") or i.get("title_search"), "codigo": i.get("sku"),
              "marca": i.get("brand_claimed"), "fonte": sources.get(i["source_id"], {}).get("name", i["source_id"]),
              "origem": "nossa base" if i["source_group"] == "internal" else "concorrência",
              "familia": (i.get("classification") or {}).get("family_label"), "atributos": i.get("attribute_count"),
              "precos": _prices(ctx, i), "link": "/catalogos?q=" + quote(str(i.get("sku") or i.get("title_search") or ""))}
             for i in data["items"][:args.limite]]
    return {"total": data["total"], "pagina": data["page"], "paginas": data["pages"], "exibidos": len(items), "produtos": items}


class CatalogArgs(Args):
    pass


def catalog_overview(ctx, args):
    from app.services.current_analysis import summarize_current
    from app.services.refined_catalog_database import database_manifest
    manifest = database_manifest(ctx.db, ctx.user.organization_id)
    if not manifest:
        return {"publicada": False, "observacao": "Não há base de catálogos publicada nesta organização."}
    summary = summarize_current(manifest)
    out = {"publicada": True, "data_da_base": str(manifest.get("created_at", ""))[:10], "produtos": summary.get("accepted"),
           "fontes": [{"codigo": s["code"], "nome": s["name"], "tipo": "nossa base" if s["kind"] == "own" else "concorrência",
                       "produtos": s["accepted"], "com_atributos": s["with_attributes"]} for s in summary.get("sources", [])],
           "concorrentes_x_nossa_base": [{"fonte": c["source"], "familias_que_temos_pct": c["shared_percent"],
                                         "familias_que_nao_temos_pct": c["not_found_percent"]} for c in summary.get("competitors", [])],
           "link": "/catalogos"}
    try:
        from app.routers import catalog_comparison as routes
        overview = routes.overview(db=ctx.db, auth=ctx.auth, run_id=None)
        out["comparador_de_catalogos"] = {"pares": overview.get("pares"), "decisoes": overview.get("decisoes"),
                                          "pares_com_preco_comparavel": overview.get("pares_preco_comparavel"),
                                          "link": "/comparador/catalogos"}
    except Exception:  # sem análise publicada do Comparador de catálogos
        ctx.db.rollback()
        out["comparador_de_catalogos"] = None
    return out


class CompareArgs(Args):
    produto_ids: list[uuid.UUID] = Field(min_length=2, max_length=8, description="Ids de buscar_produtos; o primeiro é a referência.")


def compare_products(ctx, args):
    from app.services.refined_catalog_database import current_comparison, current_items
    if len(set(args.produto_ids)) != len(args.produto_ids):
        raise ToolError("Produtos repetidos na comparação.")
    try:
        items = current_items(ctx.db, ctx.user.organization_id, args.produto_ids, internal=False)
    except (LookupError, ValueError) as exc:
        raise ToolError(str(exc)) from exc
    order = {str(i): n for n, i in enumerate(args.produto_ids)}
    items.sort(key=lambda i: order[i["item_id"]])
    matrix = current_comparison(items)
    names = {i["item_id"]: i.get("title_display") or i.get("title_search") for i in items}
    rows = [{"atributo": row["label"] + (f" ({row['unit']})" if row.get("unit") else ""),
             "valores": {names[k]: "; ".join(str(v["raw"]) for v in vals)[:200] for k, vals in row["values"].items()},
             "situacao": {names[k]: s["label"] for k, s in row["statuses"].items() if s["code"] != "reference"}}
            for row in matrix["rows"][:60]]
    return {"referencia": names.get(matrix["reference_id"]),
            "produtos": [{"id": i["item_id"], "nome": names[i["item_id"]], "fonte": i.get("source_name"), "marca": i.get("brand_claimed"),
                          "precos": _prices(ctx, i)} for i in items],
            "atributos": rows, "atributos_omitidos": max(0, len(matrix["rows"]) - 60),
            "observacao": "Comparação dos atributos publicados; ausência de dado não significa diferença."}


class CompetitionArgs(Args):
    texto: str = Field(default="", max_length=120, description="Produto, modelo ou código (nosso ou do concorrente).")
    familia: str = Field(default="", max_length=80)
    concorrente: str = Field(default="", max_length=60, description="Código da fonte concorrente.")
    pagina: int = Field(default=1, ge=1, le=500)
    limite: int = Field(default=15, ge=1, le=40)


def compare_competition(ctx, args):
    """Pares nosso × concorrente do Comparador de catálogos (mesma regra de preço visível por cargo)."""
    from app.routers import catalog_comparison as routes
    data = _http(lambda: routes.pairs(db=ctx.db, auth=ctx.auth, decision="", family=args.familia, own_source="",
                                      external_source=args.concorrente, q=args.texto, fila=False, preco="", page=args.pagina, run_id=None))
    items = [{"nosso_produto": p["titulo_proprio"] or p["proprio"], "empresa": p["empresa"], "concorrente": p["fonte_externa"],
              "produto_concorrente": p["titulo_externo"] or p["externo"], "familia": p["familia"], "decisao": p["decisao_rotulo"],
              "motivo": (p.get("motivo") or "")[:300] or None, "preco": p.get("preco")} for p in data["itens"][:args.limite]]
    return {"total": data["total"], "pagina": data["pagina"], "pares": items, "link": "/comparador/catalogos",
            "observacao": "Pares sugeridos pelo Comparador de catálogos; 'candidato a validar' ainda não foi confirmado pela equipe."}


# ------------------------------------------------------------------------------------------------ anexos

class AttachmentArgs(Args):
    arquivo_id: uuid.UUID = Field(description="Id de um arquivo enviado nesta conversa (aparece no histórico como [anexo ... id ...]).")
    inicio: int = Field(default=0, ge=0, description="Posição inicial do texto, para ler arquivos longos em partes.")


def read_attachment(ctx, args):
    from app.models.intelligence import IntelligenceFile
    row = ctx.db.scalar(select(IntelligenceFile).where(IntelligenceFile.id == args.arquivo_id, IntelligenceFile.user_id == ctx.user.id,
                                                       IntelligenceFile.organization_id == ctx.user.organization_id))
    if row is None or (ctx.conversation_id and row.conversation_id != ctx.conversation_id):
        raise ToolError("Arquivo não encontrado nesta conversa.")
    if not row.extracted_text:
        raise ToolError("Este arquivo é uma imagem: o conteúdo só é visto na mensagem em que foi enviado.")
    part = row.extracted_text[args.inicio:args.inicio + 20000]
    return {"arquivo": row.name, "tipo": row.kind, "inicio": args.inicio, "fim": args.inicio + len(part), "total": len(row.extracted_text),
            "conteudo_externo": True, "texto": part}


# ------------------------------------------------------------------------------------------------ pessoas e atividades

class EmployeesArgs(Args):
    nome: str = Field(default="", max_length=120, description="Parte do nome. Vazio = todos os que você pode ver.")


def list_employees(ctx, args: EmployeesArgs):
    from app.routers import meetings as routes
    data = routes.users(ctx.auth, ctx.db)
    needle = args.nome.casefold()
    items = [{"id": u["id"], "nome": u["name"], "cargo": u["role"]} for u in data["items"] if needle in u["name"].casefold()]
    note = None if ctx.user.role in MANAGERS else "Seu cargo só permite ver o seu próprio cadastro."
    return {"funcionarios": items, "observacao": note}


class EmployeeActivityArgs(Args):
    funcionario_id: uuid.UUID | None = Field(default=None, description="Vazio = o próprio funcionário. Outro funcionário exige cargo de gestor.")
    de: Day | None = Field(default=None, description="Início (padrão: hoje).")
    ate: Day | None = Field(default=None, description="Fim (padrão: igual ao início).")
    limite: int = Field(default=60, ge=1, le=200)


def employee_activity(ctx, args: EmployeeActivityArgs):
    """Registros reais do período: histórico de fornecedores, auditoria do Planner e tarefas concluídas."""
    from sqlalchemy import inspect
    from app.models.suppliers import Supplier, SupplierInteraction
    stages, scores = _supplier_config()
    users = _users(ctx)
    target = str(args.funcionario_id or ctx.user.id)
    if target not in users:
        raise ToolError("Funcionário não encontrado nesta organização.")
    if target != str(ctx.user.id) and ctx.user.role not in MANAGERS:
        raise ToolError("Seu cargo permite consultar somente as suas próprias atividades.")
    start = args.de or _today()
    end = args.ate or start
    if end < start or (end - start).days > 92:
        raise ToolError("Período inválido: use no máximo 3 meses, com início antes do fim.")
    lower, upper = _local_bounds(start, end)
    person_id = uuid.UUID(target)
    supplier_events = []
    for event, supplier in ctx.db.execute(
            select(SupplierInteraction, Supplier).join(Supplier, Supplier.id == SupplierInteraction.supplier_id)
            .where(SupplierInteraction.organization_id == ctx.user.organization_id, SupplierInteraction.actor_id == person_id,
                   SupplierInteraction.created_at >= lower, SupplierInteraction.created_at < upper)
            .order_by(SupplierInteraction.created_at.desc()).limit(args.limite)):
        supplier_events.append({"quando": _when(event.created_at), "fornecedor": supplier.name, "evento": EVENT_LABELS.get(event.event, event.event),
                                "detalhe": _event_detail(event.event, event.data, stages, scores, users), "link": supplier_link(supplier.id)})
    planner_events, completed = [], []
    if inspect(ctx.db.connection()).has_table("activities"):
        from app.models.meetings import Activity, ActivityAudit
        from app.services.meeting_activities import operational_activity
        names = {"edit": "Editou", "published": "Publicou", "approved": "Aprovou", "rejected": "Rejeitou", "comment": "Comentou"}
        for audit, activity in ctx.db.execute(
                select(ActivityAudit, Activity).join(Activity, Activity.id == ActivityAudit.activity_id)
                .where(ActivityAudit.organization_id == ctx.user.organization_id, ActivityAudit.actor_id == person_id,
                       ActivityAudit.created_at >= lower, ActivityAudit.created_at < upper, operational_activity())
                .order_by(ActivityAudit.created_at.desc()).limit(args.limite)):
            planner_events.append({"quando": _when(audit.created_at), "acao": names.get(audit.action, audit.action), "item": activity.title,
                                   "motivo": (audit.reason or "")[:300] or None, "link": activity_link(activity.id)})
        for activity in ctx.db.scalars(
                select(Activity).where(Activity.organization_id == ctx.user.organization_id, Activity.assignee_user_id == person_id,
                                       Activity.completed_at >= lower, Activity.completed_at < upper, operational_activity())
                .order_by(Activity.completed_at.desc()).limit(args.limite)):
            completed.append({"quando": _when(activity.completed_at), "item": activity.title,
                              "fornecedor": (activity.details or {}).get("supplier_name"), "link": activity_link(activity.id)})
    total = len(supplier_events) + len(planner_events) + len(completed)
    return {"funcionario": users[target].name, "periodo": [start.isoformat(), end.isoformat()],
            "historico_fornecedores": supplier_events, "acoes_no_planner": planner_events, "itens_concluidos": completed,
            "sem_registros": total == 0,
            "observacao": "Somente registros feitos no PRM. Conversas fora do sistema não aparecem, e a quantidade de registros "
                          "não mede produtividade."}


# ------------------------------------------------------------------------------------------------ registro

def _stages_text():
    stages, _ = _supplier_config()
    return ", ".join(f"{k} ({v})" for k, v in stages.items())


def registry(ctx=None) -> dict[str, Tool]:
    """Ferramentas disponíveis para este funcionário. As do Microsoft 365 só entram quando a integração está configurada
    e a conta dele está conectada (sem conta, o modelo nem recebe essas ferramentas)."""
    tools = [
        Tool("buscar_fornecedores", "Lista fornecedores do PRM visíveis para o funcionário (vendedor vê só os seus). Filtra por nome/CNPJ, score, "
             "etapa do funil, fonte/evento de origem, responsável, sem próxima ação ou com próxima ação vencida (sem retorno). "
             f"Etapas válidas: {_stages_text()}. Use antes de qualquer ação para obter o id correto; se vier mais de um "
             "fornecedor parecido, pergunte qual é.", SearchSuppliers, "read", search_suppliers, "Consultando fornecedores"),
        Tool("consultar_fornecedor", "Ficha de um fornecedor: etapa, score, responsável, próxima ação, ficha comercial, contatos, documentos, "
             "tarefas, itens do Planner ligados e histórico recente.", SupplierRef, "read", supplier_detail, "Abrindo a ficha do fornecedor"),
        Tool("consultar_interacoes", "Histórico de um fornecedor (interações registradas, mudanças de score/etapa, tarefas, documentos), do "
             "mais recente ao mais antigo, com quem fez cada registro.", InteractionsArgs, "read", supplier_interactions, "Lendo o histórico"),
        Tool("alterar_score_fornecedor", "Altera o score (temperatura) de um fornecedor: quente, morno, frio ou congelando. Registra no "
             "histórico do fornecedor.", ScoreArgs, "write", change_score, "Alterando o score", _score_preview),
        Tool("registrar_interacao", "Registra uma interação no histórico do fornecedor (ligação, e-mail, WhatsApp, reunião, negociação...). "
             "Use o texto do funcionário; não invente detalhes.", InteractionArgs, "write", register_interaction, "Registrando a interação",
             _interaction_preview),
        Tool("criar_tarefa", "Cria uma tarefa no Planner, opcionalmente ligada a um fornecedor. Precisa de prazo (data) ou da indicação "
             "explícita de que não há prazo. Sem responsável = o próprio funcionário.", CreateTaskArgs, "write", create_task,
             "Criando a tarefa", _task_preview),
        Tool("consultar_tarefas", "Itens do Planner (tarefas, cards, reuniões e follow-ups de fornecedores) num período, por situação: "
             "abertas, vencidas, concluídas ou todas. Cada item traz id e origem, usados para atualizar ou concluir.",
             TasksArgs, "read", list_tasks, "Consultando o Planner"),
        Tool("atualizar_tarefa", "Altera uma tarefa do Planner: título, descrição, prazo, horário, prioridade, situação ou responsável. "
             "Informe só o que muda.", UpdateTaskArgs, "write", update_task, "Atualizando a tarefa", _update_preview),
        Tool("concluir_tarefa", "Marca uma tarefa como concluída (do Planner ou tarefa interna de fornecedor, conforme a origem).",
             CompleteTaskArgs, "write", complete_task, "Concluindo a tarefa", _complete_preview),
        Tool("buscar_produtos", "Procura produtos na base de catálogos publicada (nossa base e concorrência): nome, código, marca, família, "
             "fonte, preços visíveis ao cargo. Fornecedores do CRM não são ligados automaticamente a produtos: para "
             "'produtos desse fornecedor', procure pela marca ou nome do fabricante.", ProductSearchArgs, "read", search_products,
             "Procurando produtos"),
        Tool("consultar_catalogo", "Situação da base de catálogos publicada: data, fontes (nossas empresas e concorrentes), quantidade de "
             "produtos e resumo do Comparador de catálogos.", CatalogArgs, "read", catalog_overview, "Consultando os catálogos"),
        Tool("comparar_produtos", "Compara de 2 a 8 produtos da base (ids de buscar_produtos) atributo por atributo; o primeiro é a "
             "referência.", CompareArgs, "read", compare_products, "Comparando produtos"),
        Tool("comparar_com_concorrencia", "Pares 'nosso produto × produto do concorrente' encontrados pelo Comparador de catálogos, com a "
             "decisão (equivalente, candidato a validar...) e preços quando o cargo permite.", CompetitionArgs, "read",
             compare_competition, "Comparando com a concorrência"),
        Tool("ler_anexo", "Lê o texto extraído de um arquivo enviado nesta conversa (PDF, planilha, documento, CSV), em partes.",
             AttachmentArgs, "read", read_attachment, "Lendo o anexo"),
        Tool("listar_funcionarios", "Funcionários ativos da organização com id e cargo (para achar o id de alguém citado pelo nome).",
             EmployeesArgs, "read", list_employees, "Consultando a equipe"),
        Tool("consultar_atividades_funcionario", "O que um funcionário registrou no PRM num período: interações e alterações em fornecedores, "
             "ações no Planner e itens concluídos. Gestores consultam qualquer funcionário; demais cargos só a si mesmos.",
             EmployeeActivityArgs, "read", employee_activity, "Levantando as atividades"),
    ]
    if ctx is not None:
        from app.services.intelligence import microsoft
        tools += microsoft.tools_for(ctx)
    return {t.name: t for t in tools}
