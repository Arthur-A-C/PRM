"""PRM Intelligence: conversas individuais, mensagens e ações executadas pela IA (trilha de auditoria).

Cada linha pertence a uma organização e a um funcionário. As ações guardam os parâmetros exatos, o estado
(executada, aguardando confirmação, confirmada, recusada, falhou, expirada) e o resultado devolvido pelo PRM.
"""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text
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



class IntelligenceFile(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Arquivo enviado no chat. O conteúdo fica em disco (PRM_INTELLIGENCE_STORAGE_DIR); aqui ficam os metadados e o
    texto extraído (planilhas, documentos, PDF) usado na conversa."""
    __tablename__ = "intelligence_files"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("intelligence_conversations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("intelligence_messages.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(200))
    media_type: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(20))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    extracted_text: Mapped[str] = mapped_column(Text, default="")


class IntelligenceExternalAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Conta externa ligada por um funcionário (hoje: Microsoft). Tokens cifrados com AES-GCM, vinculados ao usuário
    (dado associado = id do usuário): o token de uma pessoa não decifra na linha de outra."""
    __tablename__ = "intelligence_external_accounts"
    __table_args__ = (Index("uq_intelligence_external_accounts_user_provider", "user_id", "provider", unique=True),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    provider: Mapped[str] = mapped_column(String(30))
    account_email: Mapped[str] = mapped_column(String(320), default="")
    account_name: Mapped[str] = mapped_column(String(200), default="")
    account_kind: Mapped[str] = mapped_column(String(20), default="")  # pessoal | corporativa
    scopes: Mapped[str] = mapped_column(Text, default="")
    token_key_id: Mapped[str] = mapped_column(String(32), default="")
    token_ciphertext: Mapped[str] = mapped_column(Text, default="")
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")


class IntelligenceServiceToken(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Token de automação (n8n). Age sempre como um funcionário real (``user_id``), com as permissões dele e
    apenas nos escopos listados. Só o hash fica no banco."""
    __tablename__ = "intelligence_service_tokens"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[str] = mapped_column(Text, default="")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IntelligenceAutomationRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Cada chamada de automação: quem (token/funcionário), o quê, resultado. A chave de idempotência evita repetir
    a mesma entrega (por exemplo, o mesmo resumo diário duas vezes)."""
    __tablename__ = "intelligence_automation_runs"
    __table_args__ = (Index("uq_intelligence_automation_runs_token_key", "token_id", "idempotency_key", unique=True),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    token_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("intelligence_service_tokens.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(String(80))
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    summary: Mapped[dict] = mapped_column(JSON, default=dict)


class IntelligenceMemory(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Memória individual persistente do funcionário entre conversas diferentes.

    Sempre isolada por organização e usuário; nunca compartilhada entre funcionários nem acessível a gestores.
    """
    __tablename__ = "intelligence_memories"
    __table_args__ = (Index("ix_intelligence_memories_user_active", "user_id", "archived_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    category: Mapped[str] = mapped_column(String(40), default="contexto")
    subject: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text, default="")
    keywords: Mapped[str] = mapped_column(Text, default="")
    source_conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("intelligence_conversations.id"), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IntelligenceCalendarLink(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Vínculo de sincronização entre uma reunião do Planner (``Meeting``) e um evento no Outlook do funcionário."""
    __tablename__ = "intelligence_calendar_links"
    __table_args__ = (
        Index("uq_intelligence_cal_links_user_meeting", "user_id", "provider", "meeting_id", unique=True),
        Index("ix_intelligence_cal_links_ext", "user_id", "provider", "external_event_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    meeting_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("meetings.id"), index=True)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("activities.id"), nullable=True)
    provider: Mapped[str] = mapped_column(String(30), default="microsoft")
    external_event_id: Mapped[str] = mapped_column(String(400), default="")
    external_web_link: Mapped[str] = mapped_column(Text, default="")
    teams_join_url: Mapped[str] = mapped_column(Text, default="")
    sync_status: Mapped[str] = mapped_column(String(20), default="synced")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")


class IntelligenceEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Acontecimento proativo detectado pelo backend/integrações para um funcionário específico.

    Deduplicado por ``(user_id, dedup_key)``; nunca compartilhado entre funcionários.
    """
    __tablename__ = "intelligence_events"
    __table_args__ = (
        Index("uq_intelligence_events_user_dedup", "user_id", "dedup_key", unique=True),
        Index("ix_intelligence_events_user_status", "user_id", "status", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(60), index=True)
    dedup_key: Mapped[str] = mapped_column(String(200))
    priority: Mapped[str] = mapped_column(String(20), default="normal")
    status: Mapped[str] = mapped_column(String(20), default="pendente")  # pendente | adiado | dispensado | resolvido
    snooze_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    title: Mapped[str] = mapped_column(String(240))
    message: Mapped[str] = mapped_column(Text, default="")
    source_kind: Mapped[str] = mapped_column(String(40), default="")
    source_id: Mapped[str] = mapped_column(String(200), default="")
    source_link: Mapped[str] = mapped_column(String(400), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    suggested_actions: Mapped[list] = mapped_column(JSON, default=list)
    ai_enriched: Mapped[bool] = mapped_column(Boolean, default=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("intelligence_conversations.id", ondelete="SET NULL"), nullable=True, index=True)
    is_confidential: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)


class IntelligenceUserPreference(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Preferências individuais de agenda, horários de trabalho, indisponibilidades e alertas proativos."""
    __tablename__ = "intelligence_user_preferences"
    __table_args__ = (Index("uq_intelligence_user_prefs_user", "user_id", unique=True),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    work_start: Mapped[str] = mapped_column(String(5), default="08:00")
    work_end: Mapped[str] = mapped_column(String(5), default="18:00")
    work_days: Mapped[list] = mapped_column(JSON, default=lambda: [0, 1, 2, 3, 4])
    lunch_start: Mapped[str] = mapped_column(String(5), default="12:00")
    lunch_end: Mapped[str] = mapped_column(String(5), default="13:00")
    buffer_minutes: Mapped[int] = mapped_column(Integer, default=0)
    min_meeting_start: Mapped[str | None] = mapped_column(String(5), nullable=True)
    avoid_friday_afternoon: Mapped[bool] = mapped_column(Boolean, default=False)
    preferred_supplier_period: Mapped[str] = mapped_column(String(20), default="")
    meeting_reminder_minutes: Mapped[int] = mapped_column(Integer, default=30)
    timezone: Mapped[str] = mapped_column(String(64), default="America/Sao_Paulo")
    unavailable_blocks: Mapped[list] = mapped_column(JSON, default=list)
    proactive_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    quiet_hours_start: Mapped[str] = mapped_column(String(5), default="19:00")
    quiet_hours_end: Mapped[str] = mapped_column(String(5), default="08:00")
    max_daily_proactive: Mapped[int] = mapped_column(Integer, default=20)
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    muted_event_types: Mapped[list] = mapped_column(JSON, default=list)
    outlook_monitoring_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    unanswered_followup_days: Mapped[int] = mapped_column(Integer, default=4)
    daily_briefing_hour: Mapped[str] = mapped_column(String(5), default="08:30")


class IntelligenceScheduleHold(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Reserva temporária de horário (participante ou sala) para evitar conflito em agendamentos simultâneos."""
    __tablename__ = "intelligence_schedule_holds"
    __table_args__ = (Index("ix_intelligence_holds_window", "organization_id", "status", "start_at", "end_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    creator_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    participant_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    room_name: Mapped[str] = mapped_column(String(120), default="")
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    action_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | confirmed | released | expired
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IntelligenceEmailSignature(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Assinatura de e-mail configurada pelo funcionário e vinculada à sua conta Microsoft/empresa.

    Isolada estritamente por organização e usuário. Nunca armazena o corpo dos e-mails usados na importação.
    """
    __tablename__ = "intelligence_email_signatures"
    __table_args__ = (Index("ix_intelligence_email_sigs_user_acct", "user_id", "account_email"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("intelligence_external_accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    account_email: Mapped[str] = mapped_column(String(320), default="")
    company_label: Mapped[str] = mapped_column(String(120), default="")
    name: Mapped[str] = mapped_column(String(160), default="Principal")
    html_body: Mapped[str] = mapped_column(Text, default="")
    text_body: Mapped[str] = mapped_column(Text, default="")
    use_for_new: Mapped[bool] = mapped_column(Boolean, default=True)
    use_for_replies: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_include: Mapped[bool] = mapped_column(Boolean, default=True)
    source_kind: Mapped[str] = mapped_column(String(30), default="manual")
    source_message_ref: Mapped[str] = mapped_column(String(160), default="")
    marker_token: Mapped[str] = mapped_column(String(64), default="")


class IntelligenceEmailSignatureAsset(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Imagem/logotipo inline (cid) pertencente a uma assinatura de e-mail do funcionário."""
    __tablename__ = "intelligence_email_signature_assets"
    __table_args__ = (Index("ix_intelligence_email_sig_assets_sig", "signature_id"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    signature_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("intelligence_email_signatures.id", ondelete="CASCADE"), index=True)
    content_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    content_base64: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    is_inline: Mapped[bool] = mapped_column(Boolean, default=True)


class IntelligenceOutlookSyncState(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Cursor incremental (deltaLink) da caixa de entrada e enviados do Outlook de cada funcionário."""
    __tablename__ = "intelligence_outlook_sync_state"
    __table_args__ = (Index("uq_intel_ms_sync_user_acct", "user_id", "account_email", unique=True),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    account_email: Mapped[str] = mapped_column(String(320), default="")
    inbox_delta_link: Mapped[str] = mapped_column(Text, default="")
    sent_delta_link: Mapped[str] = mapped_column(Text, default="")
    inbox_last_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")


class IntelligenceTrackedThread(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Conversa/e-mail enviado pelo funcionário (no PRM ou direto no Outlook) monitorado quanto a respostas ou pendência."""
    __tablename__ = "intelligence_tracked_threads"
    __table_args__ = (
        Index("uq_intel_tracked_user_sent", "user_id", "sent_message_id", unique=True),
        Index("ix_intel_tracked_pending", "user_id", "has_reply", "sent_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    account_email: Mapped[str] = mapped_column(String(320), default="")
    conversation_id_ext: Mapped[str] = mapped_column(String(400), default="", index=True)
    internet_message_id: Mapped[str] = mapped_column(String(400), default="", index=True)
    sent_message_id: Mapped[str] = mapped_column(String(400))
    subject: Mapped[str] = mapped_column(String(300), default="")
    recipients_json: Mapped[list] = mapped_column(JSON, default=list)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier_name: Mapped[str] = mapped_column(String(200), default="")
    has_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    last_reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reply_message_id: Mapped[str] = mapped_column(String(400), default="")
    reply_kind: Mapped[str] = mapped_column(String(40), default="")
    followup_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_confidential: Mapped[bool] = mapped_column(Boolean, default=False)


INTELLIGENCE_MODELS = (IntelligenceConversation, IntelligenceMessage, IntelligenceAction, IntelligenceFile,
                       IntelligenceExternalAccount, IntelligenceServiceToken, IntelligenceAutomationRun,
                       IntelligenceMemory, IntelligenceCalendarLink,
                       IntelligenceEvent, IntelligenceUserPreference, IntelligenceScheduleHold,
                       IntelligenceEmailSignature, IntelligenceEmailSignatureAsset,
                       IntelligenceOutlookSyncState, IntelligenceTrackedThread)
