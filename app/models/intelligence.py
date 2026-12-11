"""PRM Intelligence: conversas individuais, mensagens e ações executadas pela IA (trilha de auditoria).

Cada linha pertence a uma organização e a um funcionário. As ações guardam os parâmetros exatos, o estado
(executada, aguardando confirmação, confirmada, recusada, falhou, expirada) e o resultado devolvido pelo PRM.
"""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class IntelligenceConversation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "intelligence_conversations"
    __table_args__ = (Index("ix_intelligence_conversations_user_updated", "user_id", "updated_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="Nova conversa")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IntelligenceMessage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """role: user (pedido do funcionário), assistant (resposta final da IA), event (registro do sistema,
    p. ex. uma ação confirmada). O texto é o que o funcionário vê; ``data`` guarda ações, uso e erros."""
    __tablename__ = "intelligence_messages"
    __table_args__ = (Index("ix_intelligence_messages_conversation_seq", "conversation_id", "seq"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("intelligence_conversations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(20))
    text: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class IntelligenceAction(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "intelligence_actions"
    __table_args__ = (Index("ix_intelligence_actions_user_created", "user_id", "created_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("intelligence_conversations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    tool: Mapped[str] = mapped_column(String(80))
    risk: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(30), index=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    params_hash: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


INTELLIGENCE_MODELS = (IntelligenceConversation, IntelligenceMessage, IntelligenceAction)
