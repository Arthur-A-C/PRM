"""API do PRM Intelligence (interface única de conversa). Desligada por padrão: com PRM_INTELLIGENCE_ENABLED=false
todas as rotas respondem 404 e o menu não aparece. A chave da API de IA fica só no servidor."""
import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.services.access import MANAGERS
from app.services.intelligence import engine, providers
from app.services.security import secrets_match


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
    text: str = Field(min_length=1, max_length=50000)


@router.get("/config")
def config(auth: CurrentAuth, settings: AppSettings):
    configured = bool(settings.intelligence_model.strip() and providers.anthropic_key(settings)) \
        if settings.intelligence_provider.strip().lower() == "anthropic" else False
    return {"configured": configured, "provider": settings.intelligence_provider, "model": settings.intelligence_model,
            "confirm_writes": settings.intelligence_confirm_writes, "max_message_chars": settings.intelligence_max_message_chars,
            "daily_requests": settings.intelligence_daily_requests_per_user, "user": {"name": auth.user.name, "role": auth.user.role},
            "suggestions": SUGGESTIONS["gestor" if auth.user.role in MANAGERS else "vendedor"],
            "integrations": {"outlook": False, "calendar": False, "teams": False, "whatsapp": False, "n8n": False}}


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


@router.post("/conversations/{identifier}/messages", dependencies=WRITE)
def message(identifier: uuid.UUID, body: MessageInput, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    try:
        engine.conversation_scope(db, auth.user, identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    db.rollback()  # encerra a leitura: a pergunta roda numa sessão própria, na thread do streaming
    bind = db.get_bind()
    turn = engine.Turn(lambda: Session(bind), settings, auth.user.id, identifier, body.text)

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
