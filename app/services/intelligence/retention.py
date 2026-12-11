"""Política de retenção do PRM Intelligence (LGPD): conversas sem atividade há mais de PRM_INTELLIGENCE_RETENTION_DAYS dias
perdem o conteúdo (mensagens e anexos, inclusive os arquivos em disco). A trilha de auditoria das ações continua (quem,
qual ferramenta, quando, situação), mas sem os parâmetros e resultados, que podem conter dados pessoais.

Roda no worker de alertas (no máximo uma vez por hora) e pode ser chamada manualmente: scripts/intelligence_retention.py.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update

from app.models.intelligence import IntelligenceAction, IntelligenceConversation, IntelligenceFile, IntelligenceMessage
from app.services.intelligence import files as file_store

PURGED_TITLE = "Conversa expurgada (retenção)"


def purge(db, settings, now=None, batch=200) -> dict:
    now = now or datetime.now(timezone.utc)
    limit = now - timedelta(days=settings.intelligence_retention_days)
    old = list(db.scalars(select(IntelligenceConversation).where(IntelligenceConversation.updated_at < limit,
                                                                 IntelligenceConversation.title != PURGED_TITLE).limit(batch)))
    counts = {"conversas": 0, "mensagens": 0, "arquivos": 0, "acoes_anonimizadas": 0}
    for conversation in old:
        for row in db.scalars(select(IntelligenceFile).where(IntelligenceFile.conversation_id == conversation.id)):
            file_store.remove(settings, row)
            counts["arquivos"] += 1
        db.execute(delete(IntelligenceFile).where(IntelligenceFile.conversation_id == conversation.id))
        counts["mensagens"] += db.execute(delete(IntelligenceMessage).where(IntelligenceMessage.conversation_id == conversation.id)).rowcount or 0
        counts["acoes_anonimizadas"] += db.execute(
            update(IntelligenceAction).where(IntelligenceAction.conversation_id == conversation.id)
            .values(params={"expurgado": True}, result={}, summary="(expurgado pela política de retenção)", error="")).rowcount or 0
        conversation.title = PURGED_TITLE
        conversation.archived_at = conversation.archived_at or now
        counts["conversas"] += 1
    db.commit()
    return counts
