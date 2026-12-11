"""Endpoints de automação do PRM Intelligence (n8n ou outro orquestrador).

- Desligados por padrão (PRM_INTELLIGENCE_AUTOMATION_ENABLED=false) e sempre que o PRM Intelligence estiver desligado.
- Autenticação: ``Authorization: Bearer <token>`` criado por scripts/intelligence_service_token.py. O token pertence a um
  funcionário real e só pode usar os escopos que recebeu; tudo roda com as permissões desse funcionário (as mesmas
  ferramentas e rotas do chat), então nenhuma regra de negócio é duplicada no n8n.
- Cada chamada fica registrada em ``intelligence_automation_runs``; ``/entregar`` é idempotente pela chave enviada.
- Nada aqui envia mensagens para fora: a entrega é um aviso dentro do PRM Intelligence do próprio funcionário.
"""
import hashlib
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.dependencies import AppSettings, DbSession
from app.models import User
from app.models.intelligence import IntelligenceAutomationRun, IntelligenceConversation, IntelligenceServiceToken
from app.services.access import MANAGERS
from app.services.intelligence import engine, tools as T
from app.services.intelligence.tools import ToolContext, ToolError, ZONE

SCOPES = {"tarefas", "reunioes", "negociacoes", "resumo", "emails", "entregar"}
INBOX_TITLE = "Avisos automáticos"


def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class Caller(SimpleNamespace):
    pass


def caller(db: DbSession, settings: AppSettings, authorization: Annotated[str | None, Header()] = None) -> Caller:
    if not (settings.intelligence_enabled and settings.intelligence_automation_enabled):
        raise HTTPException(404, "Não encontrado.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Token de automação ausente.")
    token = db.scalar(select(IntelligenceServiceToken).where(IntelligenceServiceToken.token_hash == token_hash(authorization[7:].strip()),
                                                             IntelligenceServiceToken.revoked_at.is_(None)))
    user = db.get(User, token.user_id) if token else None
    if token is None or user is None or not user.active or user.organization_id != token.organization_id:
        raise HTTPException(401, "Token de automação inválido ou revogado.")
    token.last_used_at = datetime.now(timezone.utc)
    return Caller(token=token, user=user, scopes=set(token.scopes.split()), ctx=ToolContext(db, SimpleNamespace(user=user), settings))


Auth = Annotated[Caller, Depends(caller)]
router = APIRouter(prefix="/api/v1/intelligence-automation", tags=["PRM Intelligence — automação"])


def _need(c, scope):
    if scope not in c.scopes:
        raise HTTPException(403, f"Este token não tem o escopo '{scope}'.")


def _run(db, c, endpoint, call, key=None):
    try:
        result = call()
        status = "ok"
    except ToolError as exc:
        db.rollback()
        result, status = {"erro": str(exc)}, "erro"
    db.add(IntelligenceAutomationRun(organization_id=c.user.organization_id, token_id=c.token.id, user_id=c.user.id, endpoint=endpoint,
                                     idempotency_key=key, status=status,
                                     summary={k: (len(v) if isinstance(v, list) else v) for k, v in result.items() if not isinstance(v, dict)}))
    db.commit()
    if status == "erro":
        raise HTTPException(422, result["erro"])
    return result


def _today():
    return datetime.now(ZONE).date()


@router.get("/tarefas")
def due_tasks(c: Auth, db: DbSession, dias: Annotated[int, Query(ge=0, le=14)] = 1):
    """Tarefas do funcionário vencidas ou com prazo até hoje + ``dias`` (lembretes)."""
    _need(c, "tarefas")
    today = _today()

    def call():
        late = T.list_tasks(c.ctx, T.TasksArgs(situacao="vencidas", de=today - timedelta(days=60), ate=today, incluir_reunioes=False, limite=100))
        soon = T.list_tasks(c.ctx, T.TasksArgs(situacao="abertas", de=today, ate=today + timedelta(days=dias), incluir_reunioes=False, limite=100))
        return {"vencidas": late["itens"], "a_vencer": [i for i in soon["itens"] if not i["vencida"]]}
    return _run(db, c, "tarefas", call)


@router.get("/reunioes")
def meetings(c: Auth, db: DbSession, horas: Annotated[int, Query(ge=1, le=168)] = 24):
    """Reuniões do Planner (e do Outlook, se a conta estiver conectada) nas próximas ``horas``."""
    _need(c, "reunioes")
    today = _today()

    def call():
        planner = T.list_tasks(c.ctx, T.TasksArgs(situacao="abertas", de=today, ate=today + timedelta(days=horas // 24 + 1),
                                                  incluir_reunioes=True, limite=100))
        items = [i for i in planner["itens"] if i["tipo"] == "Reunião"]
        outlook = []
        from app.services.intelligence import microsoft
        if microsoft.configured(c.ctx.settings) and microsoft.account_for(db, c.user):
            try:
                outlook = microsoft.list_events(c.ctx, microsoft.CalendarArgs(de=today, ate=today + timedelta(days=horas // 24 + 1)))["eventos"]
            except (ToolError, microsoft.MicrosoftError):
                outlook = []
        return {"planner": items, "outlook": outlook}
    return _run(db, c, "reunioes", call)


@router.get("/negociacoes")
def pending_negotiations(c: Auth, db: DbSession):
    """Fornecedores com próxima ação vencida e os que estão em 'Aguardando retorno' (no escopo do funcionário)."""
    _need(c, "negociacoes")

    def call():
        late = T.search_suppliers(c.ctx, T.SearchSuppliers(proxima_acao_vencida=True, limite=50))
        waiting = T.search_suppliers(c.ctx, T.SearchSuppliers(etapa="aguardando", limite=50))
        return {"proxima_acao_vencida": late["fornecedores"], "aguardando_retorno": waiting["fornecedores"]}
    return _run(db, c, "negociacoes", call)


@router.get("/resumo")
def daily_summary(c: Auth, db: DbSession, dia: date | None = None, funcionario_id: uuid.UUID | None = None):
    """Atividades registradas no PRM num dia. Funcionário diferente do dono do token exige token de gestor."""
    _need(c, "resumo")
    return _run(db, c, "resumo", lambda: T.employee_activity(c.ctx, T.EmployeeActivityArgs(funcionario_id=funcionario_id, de=dia or _today())))


@router.get("/emails")
def new_emails(c: Auth, db: DbSession, desde: Annotated[str, Query(max_length=40)] = ""):
    """E-mails recebidos desde ``desde`` (ISO 8601; padrão: 1 hora) e quais parecem respostas de fornecedores."""
    _need(c, "emails")
    from app.services.intelligence import microsoft
    try:
        parsed = datetime.fromisoformat(desde.replace("Z", "+00:00")) if desde else None
    except ValueError:
        raise HTTPException(422, "Parâmetro 'desde' inválido (use ISO 8601).")
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    since = (parsed or datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(timezone.utc)

    def call():
        if not (microsoft.configured(c.ctx.settings) and microsoft.account_for(db, c.user)):
            raise ToolError("Conta Microsoft do funcionário não conectada.")
        data = microsoft.graph(c.ctx, "GET", "/me/messages", params={
            "$filter": f"receivedDateTime ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}", "$orderby": "receivedDateTime desc", "$top": 50,
            "$select": "id,conversationId,subject,from,toRecipients,receivedDateTime,isRead,hasAttachments,bodyPreview,webLink"})
        emails = [microsoft._message(m) for m in data.get("value", [])]
        matches = supplier_matches(c.ctx, emails)
        cursor = max((e["recebido_em"] for e in emails if e.get("recebido_em")), default=since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return {"emails": emails, "respostas_de_fornecedores": matches, "cursor": cursor}
    return _run(db, c, "emails", call)


PUBLIC_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "outlook.com.br", "hotmail.com", "hotmail.com.br",
    "live.com", "msn.com", "yahoo.com", "yahoo.com.br", "icloud.com", "me.com",
    "uol.com.br", "bol.com.br", "terra.com.br", "ig.com.br", "proton.me", "protonmail.com",
})


def supplier_matches(ctx, emails):
    """Liga e-mails a fornecedores visíveis ao funcionário pelo e-mail dos contatos ou pelo domínio do site."""
    from urllib.parse import urlsplit
    from app.models.suppliers import Supplier, SupplierContact
    query = select(Supplier).where(Supplier.organization_id == ctx.user.organization_id, Supplier.archived_at.is_(None))
    if ctx.user.role not in MANAGERS:
        query = query.where(Supplier.responsible_user_id == ctx.user.id)
    suppliers = {s.id: s for s in ctx.db.scalars(query)}
    by_email, by_domain = {}, {}
    for contact in ctx.db.scalars(select(SupplierContact).where(SupplierContact.supplier_id.in_(list(suppliers) or [uuid.uuid4()]))):
        email = ((contact.data or {}).get("email") or "").strip().lower()
        if email:
            by_email[email] = suppliers[contact.supplier_id]
    for supplier in suppliers.values():
        site = ((supplier.data or {}).get("website") or "").strip().lower()
        host = (urlsplit(site if "//" in site else "//" + site).hostname or "").removeprefix("www.")
        if host and host not in PUBLIC_EMAIL_DOMAINS:
            by_domain[host] = supplier
    out = []
    for email in emails:
        address = email["de"].rsplit("<", 1)[-1].rstrip(">").strip().lower()
        supplier = by_email.get(address) or by_domain.get(address.split("@")[-1])
        if supplier:
            out.append({"email_id": email["id"], "assunto": email["assunto"], "de": email["de"], "fornecedor": supplier.name,
                        "fornecedor_id": str(supplier.id), "score": supplier.score, "link": T.supplier_link(supplier.id)})
    return out


class Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chave: str = Field(min_length=3, max_length=200, description="Chave de idempotência (ex.: resumo-2026-12-12).")
    titulo: str = Field(min_length=3, max_length=200)
    texto: str = Field(min_length=1, max_length=20000)


@router.post("/entregar")
def deliver(body: Delivery, c: Auth, db: DbSession):
    """Entrega um aviso na conversa "Avisos automáticos" do funcionário dentro do PRM Intelligence (uma vez por chave)."""
    _need(c, "entregar")
    existing = db.scalar(select(IntelligenceAutomationRun).where(IntelligenceAutomationRun.token_id == c.token.id,
                                                                 IntelligenceAutomationRun.idempotency_key == body.chave))
    if existing:
        return {"entregue": False, "repetido": True}
    conversation = db.scalar(select(IntelligenceConversation).where(IntelligenceConversation.user_id == c.user.id,
                                                                    IntelligenceConversation.title == INBOX_TITLE,
                                                                    IntelligenceConversation.archived_at.is_(None)))
    if conversation is None:
        conversation = engine.create_conversation(db, c.user)
        conversation.title = INBOX_TITLE
    engine._append(db, conversation, c.user, "event", f"{body.titulo}\n\n{body.texto}", {"automation": c.token.name})
    db.add(IntelligenceAutomationRun(organization_id=c.user.organization_id, token_id=c.token.id, user_id=c.user.id, endpoint="entregar",
                                     idempotency_key=body.chave, status="ok", summary={"titulo": body.titulo}))
    try:
        db.commit()
    except IntegrityError:  # duas entregas simultâneas com a mesma chave: só a primeira vale
        db.rollback()
        return {"entregue": False, "repetido": True}
    return {"entregue": True, "repetido": False, "conversa_id": str(conversation.id)}
