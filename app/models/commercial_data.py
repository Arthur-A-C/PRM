"""Importação de fornecedores por CSV e Central de Exportações: execuções auditáveis por organização."""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class SupplierImportRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Uma planilha enviada: detecção, linhas lidas (texto puro), mapeamento, decisões e relatório final.

    `file_sha256` + mapeamento dão a idempotência: o mesmo arquivo já importado é reconhecido e não duplica registros."""
    __tablename__ = "supplier_import_runs"
    __table_args__ = (
        CheckConstraint("status IN ('previewed','completed','failed')", name="supplier_import_status_allowed"),
        Index("ix_supplier_import_org_sha", "organization_id", "file_sha256"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    file_name: Mapped[str] = mapped_column(String(200))
    file_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="previewed")
    rows_total: Mapped[int] = mapped_column(Integer, default=0)
    detection: Mapped[dict] = mapped_column(JSON, default=dict)
    data: Mapped[dict] = mapped_column(JSON, default=dict)        # cabeçalhos e linhas (texto), descartados após 7 dias
    mapping: Mapped[dict] = mapped_column(JSON, default=dict)
    report: Mapped[dict] = mapped_column(JSON, default=dict)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DataExportJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Pedido de exportação: conjuntos, campos, filtros, progresso, arquivo gerado, expiração e downloads (auditoria)."""
    __tablename__ = "data_export_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','completed','failed','expired')", name="data_export_status_allowed"),
        CheckConstraint("format IN ('csv','xlsx','zip')", name="data_export_format_allowed"),
        Index("ix_data_export_org_actor_created", "organization_id", "actor_id", "created_at"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    format: Mapped[str] = mapped_column(String(10))
    request: Mapped[dict] = mapped_column(JSON, default=dict)
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    file_name: Mapped[str] = mapped_column(String(200), default="")
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    audit: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


COMMERCIAL_DATA_MODELS = (SupplierImportRun, DataExportJob)
