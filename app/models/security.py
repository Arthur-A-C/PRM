"""Central de Segurança: segundo fator (TOTP), estados de autenticação incompleta, política por cargo,
eventos de segurança e autorizações reforçadas para operações nas lojas.

Tudo aqui é aditivo (tabelas novas). A versão anterior do PRM ignora estas tabelas e continua funcionando.
Nenhuma coluna guarda segredo em claro: o segredo TOTP é cifrado (AES-GCM, chave fora do banco), códigos de
recuperação e tokens de desafio são guardados só como hash.
"""

import uuid
from datetime import datetime

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String,
                        Text, UniqueConstraint, func)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin


class UserMFA(UUIDPrimaryKeyMixin, Base):
    """Um autenticador por usuário em cada estado: no máximo um ativo e um pendente (troca de celular)."""

    __tablename__ = "user_mfa"
    __table_args__ = (
        UniqueConstraint("user_id", "status", name="user_status"),
        CheckConstraint("status IN ('pending', 'active')", name="status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    secret_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    pending_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_step: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RecoveryCode(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "mfa_recovery_codes"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthChallenge(UUIDPrimaryKeyMixin, Base):
    """Autenticação incompleta (senha correta, falta o 2º fator ou o cadastro obrigatório do autenticador).

    Nunca é uma sessão: fica fora da tabela sessions, então nenhuma rota autenticada, página ou API a aceita.
    """

    __tablename__ = "auth_challenges"
    __table_args__ = (CheckConstraint("purpose IN ('totp', 'enroll')", name="purpose"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    purpose: Mapped[str] = mapped_column(String(10), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(64))


class SecurityPolicy(Base):
    """Exigência de 2FA por cargo. enforce_from no futuro = período de adaptação (aviso, sem bloqueio)."""

    __tablename__ = "security_policies"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"),
                                                       primary_key=True)
    role: Mapped[str] = mapped_column(String(20), primary_key=True)
    require_mfa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enforce_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SecurityEvent(UUIDPrimaryKeyMixin, Base):
    """Trilha de auditoria de segurança. details nunca contém senha, segredo, código, token ou QR Code."""

    __tablename__ = "security_events"
    __table_args__ = (Index("ix_security_events_org_at", "organization_id", "at"),
                      Index("ix_security_events_subject_at", "subject_id", "at"))

    organization_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    event: Mapped[str] = mapped_column(String(60), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    subject_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    ip: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Eventos que o próprio usuário precisa ver (2FA alterado/removido, sessões encerradas por um administrador).
    notify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StoreWriteAuthorization(UUIDPrimaryKeyMixin, Base):
    """Autorização persistente, limitada a um escopo (lote/loja/finalidade) e com validade, criada só depois de
    uma autenticação forte recente. O worker confere esta linha antes de gravar; não guarda código TOTP nem
    depende de sessão aberta."""

    __tablename__ = "store_write_authorizations"
    __table_args__ = (Index("ix_store_write_authorizations_user", "user_id", "revoked_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"),
                                                       nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sessions.id", ondelete="SET NULL"))
    purpose: Mapped[str] = mapped_column(String(40), nullable=False)
    scope: Mapped[str] = mapped_column(String(200), nullable=False)
    items_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mfa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(120))
