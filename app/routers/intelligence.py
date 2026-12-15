"""API do PRM Intelligence (interface única de conversa). Desligada por padrão: com PRM_INTELLIGENCE_ENABLED=false
todas as rotas respondem 404 e o menu não aparece. A chave da API de IA e os tokens Microsoft ficam só no servidor."""
import json
import logging
import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.services.access import MANAGERS
from app.services.intelligence import engine, files as file_store, memory as memory_store, microsoft, proactive as proactive_service, providers, signatures as signature_store, usage
from app.services.intelligence.tools import ZONE, ToolContext, ToolError
from app.services.security import secrets_match


log = logging.getLogger("prm.intelligence.router")


def enabled(settings: AppSettings):
    if not settings.intelligence_enabled:
        raise HTTPException(404, "Não encontrado.")


def guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "CSRF inválido.")


router = APIRouter(prefix="/api/v1/intelligence", tags=["PRM Intelligence"], dependencies=[Depends(enabled)])
WRITE = [Depends(guard)]

SUGGESTIONS = {
    "vendedor": ["Quais são minhas tarefas pendentes?", "Quais dos meus fornecedores estão sem retorno?",
                 "Me mostra o histórico de interações do fornecedor …", "Cria uma tarefa para eu ligar para … na segunda-feira"],
    "gestor": ["Quais fornecedores estão classificados como quentes?", "O que a equipe registrou hoje com os fornecedores?",
               "Quais negociações estão aguardando retorno?", "Quais tarefas da equipe estão vencidas?"],
}


class MessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=50000)
    file_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)


def _today():
    return datetime.now(ZONE).date()


@router.get("/config")
def config(auth: CurrentAuth, db: DbSession, settings: AppSettings):
    configured = bool(settings.intelligence_model.strip() and providers.anthropic_key(settings)) \
        if settings.intelligence_provider.strip().lower() == "anthropic" else False
    today = usage.report(db, auth.user.organization_id, _today(), _today(), auth.user.id)["total"]
    return {"configured": configured, "provider": settings.intelligence_provider, "model": settings.intelligence_model,
            "confirm_writes": settings.intelligence_confirm_writes, "max_message_chars": settings.intelligence_max_message_chars,
            "daily_requests": settings.intelligence_daily_requests_per_user, "user": {"name": auth.user.name, "role": auth.user.role},
            "suggestions": SUGGESTIONS["gestor" if auth.user.role in MANAGERS else "vendedor"],
            "files": {"max_mb": settings.intelligence_max_file_mb, "max_per_message": settings.intelligence_max_files_per_message,
                      "accept": ".png,.jpg,.jpeg,.webp,.gif,.pdf,.xlsx,.csv,.docx,.txt,.md,.html,.htm,.xml,.json,.rtf,.vtt,.zip"},
            "usage_today": {"perguntas": today["perguntas"], "custo_usd": today["custo_usd"]},
            "memories_count": memory_store.count_memories(db, auth.user),
            "signatures_count": signature_store.count_signatures(db, auth.user),
            "proactive_count": len(proactive_service.list_active_events(db, auth.user, limit=20)),
            "microsoft": microsoft.status(db, settings, auth.user),
            "integrations": {"outlook": True, "calendar": True, "teams": True, "whatsapp": False, "n8n": settings.intelligence_automation_enabled}}


@router.get("/usage")
def consumption(auth: CurrentAuth, db: DbSession, de: date | None = None, ate: date | None = None, equipe: bool = False):
    """Consumo (tokens e custo estimado). Cada um vê o seu; gestores podem ver a organização inteira (equipe=true)."""
    end = ate or _today()
    start = de or end.replace(day=1)
    if end < start or (end - start).days > 366:
        raise HTTPException(422, "Período inválido (máximo de um ano).")
    if equipe and auth.user.role not in MANAGERS:
        raise HTTPException(403, "Somente gestores consultam o consumo da equipe.")
    return usage.report(db, auth.user.organization_id, start, end, None if equipe else auth.user.id)


@router.get("/conversations")
def conversations(auth: CurrentAuth, db: DbSession):
    return {"items": engine.list_conversations(db, auth.user)}


@router.post("/conversations", dependencies=WRITE, status_code=201)
def create(auth: CurrentAuth, db: DbSession):
    conversation = engine.create_conversation(db, auth.user)
    db.commit()
    return {"id": str(conversation.id), "title": conversation.title}


@router.get("/conversations/{identifier}")
def conversation(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession):
    try:
        return engine.conversation_messages(db, auth.user, identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.delete("/conversations/{identifier}", dependencies=WRITE)
def archive(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession):
    try:
        engine.archive_conversation(db, auth.user, identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    db.commit()
    return {"ok": True}


@router.post("/conversations/{identifier}/files", dependencies=WRITE, status_code=201)
def upload(identifier: uuid.UUID, file: Annotated[UploadFile, File()], auth: CurrentAuth, db: DbSession, settings: AppSettings):
    try:
        conversation = engine.conversation_scope(db, auth.user, identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    limit = settings.intelligence_max_file_mb * 1024 * 1024
    data = file.file.read(limit + 1)
    try:
        row = file_store.save(db, settings, auth.user, conversation, file.filename or "arquivo", data)
    except file_store.FileRejected as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:  # pasta de anexos sem permissão ou cheia: erro claro, sem detalhes do servidor
        db.rollback()
        raise HTTPException(503, "Armazenamento de anexos indisponível no servidor. Avise o administrador.") from exc
    db.commit()
    return file_store.describe(row)


@router.post("/conversations/{identifier}/messages", dependencies=WRITE)
def message(identifier: uuid.UUID, body: MessageInput, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    try:
        engine.conversation_scope(db, auth.user, identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    db.rollback()  # encerra a leitura: a pergunta roda numa sessão própria, na thread do streaming
    bind = db.get_bind()
    turn = engine.Turn(lambda: Session(bind), settings, auth.user.id, identifier, body.text, file_ids=body.file_ids)

    def events():
        for event in turn.stream():
            kind = event.pop("event")
            yield f"event: {kind}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _decide(identifier, approve, auth, db, settings):
    try:
        return engine.decide(db, auth.user, settings, identifier, approve)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except engine.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/actions/{identifier}/confirm", dependencies=WRITE)
def confirm(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    return _decide(identifier, True, auth, db, settings)


@router.post("/actions/{identifier}/reject", dependencies=WRITE)
def reject(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    return _decide(identifier, False, auth, db, settings)


# ------------------------------------------------------------------------------------------------ Microsoft 365

@router.get("/microsoft/status")
def microsoft_status(auth: CurrentAuth, db: DbSession, settings: AppSettings):
    return microsoft.status(db, settings, auth.user)


@router.get("/microsoft/connect")
def microsoft_connect(auth: CurrentAuth, settings: AppSettings, reauth: bool = False):
    try:
        url, cookie = microsoft.start(settings, auth.user, force_consent=reauth)
    except microsoft.MicrosoftError as exc:
        raise HTTPException(409, str(exc)) from exc
    response = RedirectResponse(url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(microsoft.COOKIE, cookie, max_age=600, httponly=True, secure=settings.session_cookie_secure,
                        samesite="lax", path="/api/v1/intelligence/microsoft")
    return response


@router.get("/microsoft/callback")
def microsoft_callback(request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    """Volta da Microsoft: confere state + cookie (mesmo funcionário, 10 minutos) e grava os tokens cifrados."""
    return _callback(request, auth, db, settings)


def _callback(request, auth, db, settings):
    target = "/intelligence?microsoft="
    params = request.query_params
    if params.get("error"):
        response = RedirectResponse(target + "recusado", status_code=303)
    else:
        try:
            microsoft.finish(db, settings, auth.user, params.get("code", ""), params.get("state", ""), request.cookies.get(microsoft.COOKIE))
            response = RedirectResponse(target + "conectado", status_code=303)
        except microsoft.MicrosoftError:
            db.rollback()
            response = RedirectResponse(target + "erro", status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(microsoft.COOKIE, path="/api/v1/intelligence/microsoft")
    return response


@router.post("/microsoft/disconnect", dependencies=WRITE)
def microsoft_disconnect(auth: CurrentAuth, db: DbSession):
    try:
        return {"disconnected": microsoft.disconnect(db, auth.user)}
    except SQLAlchemyError as exc:
        db.rollback()
        log.exception("Falha de banco ao desconectar Microsoft para user=%s", auth.user.id)
        raise HTTPException(
            500,
            "Não foi possível desconectar sua conta Microsoft devido a um vínculo pendente no banco. Tente novamente ou avise o suporte.",
        ) from exc
    except Exception as exc:
        db.rollback()
        log.exception("Erro inesperado ao desconectar Microsoft para user=%s", auth.user.id)
        raise HTTPException(
            500,
            "Não foi possível desconectar sua conta Microsoft no momento. Tente novamente em instantes.",
        ) from exc


# ------------------------------------------------------------------------------------------------ Memória individual

@router.get("/memories")
def list_memories(auth: CurrentAuth, db: DbSession, q: str = "", categoria: str | None = None):
    try:
        items = memory_store.list_memories(db, auth.user, query=q, category=categoria)
    except Exception as exc:
        from app.services.intelligence.tools import ToolError
        if isinstance(exc, ToolError):
            raise HTTPException(422, str(exc)) from exc
        raise
    return {"items": items}


@router.delete("/memories/{identifier}", dependencies=WRITE)
def delete_memory(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession):
    try:
        result = memory_store.delete_memory(db, auth.user, identifier=identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    db.commit()
    return result


# ------------------------------------------------------------------------------------------------ Inteligência proativa

class SnoozeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutos: int = Field(default=60, ge=5, le=1440)


@router.get("/proactive")
def proactive_list(auth: CurrentAuth, db: DbSession, settings: AppSettings, atualizar: bool = False):
    if atualizar:
        proactive_service.run_for_user(db, settings, auth.user, check_outlook=True)
        db.commit()
    return {"items": proactive_service.list_active_events(db, auth.user, limit=15)}


@router.post("/proactive/{identifier}/open", dependencies=WRITE)
def proactive_open(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession):
    from datetime import timezone
    from sqlalchemy import select
    from app.models.intelligence import IntelligenceEvent
    row = db.scalar(select(IntelligenceEvent).where(
        IntelligenceEvent.id == identifier,
        IntelligenceEvent.user_id == auth.user.id,
        IntelligenceEvent.organization_id == auth.user.organization_id,
    ))
    if row is None:
        raise HTTPException(404, "Aviso proativo não encontrado.")
    if row.read_at is None:
        row.read_at = datetime.now(timezone.utc)
    db.commit()
    return proactive_service.serialize_event(row)


@router.post("/proactive/{identifier}/dismiss", dependencies=WRITE)
def proactive_dismiss(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession):
    try:
        res = proactive_service.dismiss_event(db, auth.user, identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    db.commit()
    return res


@router.post("/proactive/{identifier}/snooze", dependencies=WRITE)
def proactive_snooze(identifier: uuid.UUID, body: SnoozeInput, auth: CurrentAuth, db: DbSession):
    try:
        res = proactive_service.snooze_event(db, auth.user, identifier, minutes=body.minutos)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    db.commit()
    return res


# ------------------------------------------------------------------------------------------------ Assinaturas de e-mail

class SignatureAssetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_id: str = Field(min_length=1, max_length=255)
    name: str = Field(default="logo.png", max_length=255)
    content_type: str = Field(default="image/png", max_length=100)
    content_base64: str = Field(min_length=4, max_length=4_000_000)


class SignatureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nome: str = Field(default="Principal", min_length=1, max_length=160)
    empresa: str = Field(default="", max_length=120)
    conta_email: str = Field(default="", max_length=320)
    html: str = Field(default="", max_length=120000)
    texto: str = Field(default="", max_length=20000)
    assets: list[SignatureAssetInput] = Field(default_factory=list, max_length=10)
    usar_novos: bool = True
    usar_respostas: bool = True
    incluir_automaticamente: bool = True
    origem: str = Field(default="manual", max_length=30)
    referencia: str = Field(default="", max_length=160)


class SignaturePatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nome: str | None = Field(default=None, max_length=160)
    empresa: str | None = Field(default=None, max_length=120)
    conta_email: str | None = Field(default=None, max_length=320)
    html: str | None = Field(default=None, max_length=120000)
    texto: str | None = Field(default=None, max_length=20000)
    assets: list[SignatureAssetInput] | None = Field(default=None, max_length=10)
    usar_novos: bool | None = None
    usar_respostas: bool | None = None
    incluir_automaticamente: bool | None = None


class SignatureExtractInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email_id: str = Field(min_length=10, max_length=400)


class SignatureCheckUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assinatura_id: uuid.UUID | None = None
    limite: int = Field(default=8, ge=1, le=15)


@router.get("/signatures")
def signatures_list(auth: CurrentAuth, db: DbSession):
    return {"items": signature_store.list_signatures(db, auth.user, with_preview_doc=True)}


@router.get("/signatures/sent-items")
def signatures_sent_items(auth: CurrentAuth, db: DbSession, settings: AppSettings, limite: int = 12):
    ctx = ToolContext(db, auth, settings)
    try:
        return signature_store.list_sent_items(ctx, limite=limite)
    except ToolError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/signatures/extract", dependencies=WRITE)
def signatures_extract(body: SignatureExtractInput, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    ctx = ToolContext(db, auth, settings)
    try:
        return signature_store.extract_from_sent_item(ctx, body.email_id)
    except ToolError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/signatures/check-update", dependencies=WRITE)
def signatures_check_update(body: SignatureCheckUpdateInput, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    ctx = ToolContext(db, auth, settings)
    try:
        return signature_store.check_signature_update_from_sent(ctx, signature_id=body.assinatura_id, limite=body.limite)
    except ToolError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/signatures/import-file", dependencies=WRITE)
def signatures_import_file(file: Annotated[UploadFile, File()], auth: CurrentAuth, settings: AppSettings):
    limit = settings.intelligence_max_file_mb * 1024 * 1024
    data = file.file.read(limit + 1)
    if not data:
        raise HTTPException(422, "Arquivo vazio.")
    if len(data) > limit:
        raise HTTPException(422, f"Arquivo maior que {settings.intelligence_max_file_mb} MB.")
    name = (file.filename or "assinatura").strip()
    lower = name.lower()
    try:
        if data.startswith(b"PK\x03\x04") or lower.endswith(".zip"):
            if not lower.endswith(".zip"):
                raise file_store.FileRejected("Para pacote de assinatura compactado, envie um arquivo .zip.")
            return signature_store.extract_signature_from_zip(data, filename=name)
        if lower.endswith((".htm", ".html")):
            decoded = file_store._decode(data)
            clean, assets, warnings = signature_store.sanitize_signature_html(decoded)
            return {
                "html": clean,
                "texto": signature_store.html_to_plain(clean),
                "assets": assets,
                "imagens_inline": [{"nome": a["name"], "content_id": a["content_id"], "tipo": a["content_type"], "tamanho": a["size"]} for a in assets],
                "avisos": warnings,
                "html_doc": signature_store.build_preview_doc("", clean, assets),
                "nome_sugerido": signature_store.Path_stem(name) or "HTML",
                "empresa_sugerida": "",
                "conta_email_sugerida": "",
            }
        if lower.endswith((".txt", ".rtf")):
            decoded = file_store._decode(data)
            plain = file_store._rtf_to_plain(decoded) if lower.endswith(".rtf") else decoded.strip()
            clean = signature_store.text_to_safe_html(plain)
            return {
                "html": clean,
                "texto": plain,
                "assets": [],
                "imagens_inline": [],
                "avisos": [],
                "html_doc": signature_store.build_preview_doc("", clean, []),
                "nome_sugerido": signature_store.Path_stem(name) or "Texto",
                "empresa_sugerida": "",
                "conta_email_sugerida": "",
            }
        raise file_store.FileRejected("Envie um pacote .zip ou arquivo .htm, .html, .rtf ou .txt da assinatura.")
    except (file_store.FileRejected, ToolError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/signatures", dependencies=WRITE, status_code=201)
def signatures_create(body: SignatureInput, auth: CurrentAuth, db: DbSession):
    try:
        return signature_store.save_signature(
            db,
            auth.user,
            name=body.nome,
            html_body=body.html,
            text_body=body.texto,
            assets=[a.model_dump() for a in body.assets] if body.assets else None,
            account_email=body.conta_email,
            company_label=body.empresa,
            use_for_new=body.usar_novos,
            use_for_replies=body.usar_respostas,
            auto_include=body.incluir_automaticamente,
            source_kind=body.origem,
            source_message_ref=body.referencia,
        )
    except ToolError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.patch("/signatures/{identifier}", dependencies=WRITE)
def signatures_update(identifier: uuid.UUID, body: SignaturePatchInput, auth: CurrentAuth, db: DbSession):
    try:
        return signature_store.update_signature_settings(
            db,
            auth.user,
            identifier,
            name=body.nome,
            company_label=body.empresa,
            account_email=body.conta_email,
            html_body=body.html,
            text_body=body.texto,
            assets=[a.model_dump() for a in body.assets] if body.assets is not None else None,
            use_for_new=body.usar_novos,
            use_for_replies=body.usar_respostas,
            auto_include=body.incluir_automaticamente,
        )
    except ToolError as exc:
        raise HTTPException(404 if "não encontrada" in str(exc) else 422, str(exc)) from exc


@router.delete("/signatures/{identifier}", dependencies=WRITE)
def signatures_delete(identifier: uuid.UUID, auth: CurrentAuth, db: DbSession):
    try:
        return signature_store.delete_signature(db, auth.user, identifier)
    except ToolError as exc:
        raise HTTPException(404 if "não encontrada" in str(exc) else 422, str(exc)) from exc
