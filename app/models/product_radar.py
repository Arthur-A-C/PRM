"""Product Radar persistence. External observations never mutate catalog products."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class RadarSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_sources"
    __table_args__ = (
        UniqueConstraint("organization_id", "base_url", name="uq_radar_source_org_url"),
        # 'discovered': site encontrado automaticamente por um SearchProvider (o provedor fica em config.provider).
        CheckConstraint("source_type IN ('configured_site', 'brave', 'discovered')", name="radar_source_type_allowed"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    base_url: Mapped[str] = mapped_column(String(1000))
    source_type: Mapped[str] = mapped_column(String(30), default="configured_site")
    region: Mapped[str] = mapped_column(String(100), default="Brasil")
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    rate_limit_seconds: Mapped[int] = mapped_column(Integer, default=2)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RadarSearch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_searches"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','completed','failed','cancelled')", name="radar_search_status_allowed"),
        Index("ix_radar_search_org_status_created", "organization_id", "status", "created_at"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    query_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    criteria: Mapped[dict] = mapped_column(JSON, default=dict)
    max_products: Mapped[int] = mapped_column(Integer, default=50)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RadarProduct(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_products"
    __table_args__ = (
        UniqueConstraint("organization_id", "canonical_key", name="uq_radar_product_org_key"),
        CheckConstraint("comparison_status IN ('registered','possible_duplicate','equivalent','potential_novelty','undetermined')", name="radar_product_comparison_allowed"),
        Index("ix_radar_product_org_status_seen", "organization_id", "comparison_status", "last_seen_at"),
        Index("ix_radar_product_org_source_url", "organization_id", "source_url"),
        Index("ix_radar_product_org_relevance", "organization_id", "relevance_score"),
        Index("ix_radar_product_org_equivalence", "organization_id", "equivalence_level"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    canonical_key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(500))
    brand: Mapped[str] = mapped_column(String(200), default="")
    manufacturer: Mapped[str] = mapped_column(String(200), default="")
    model: Mapped[str] = mapped_column(String(240), default="")
    part_number: Mapped[str] = mapped_column(String(240), default="")
    category: Mapped[str] = mapped_column(String(240), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    image_url: Mapped[str] = mapped_column(String(1500), default="")
    source_company: Mapped[str] = mapped_column(String(240), default="")
    source_url: Mapped[str] = mapped_column(String(1500))
    price: Mapped[float | None] = mapped_column(Numeric(18, 4), nullable=True)
    currency: Mapped[str] = mapped_column(String(10), default="BRL")
    specifications: Mapped[dict] = mapped_column(JSON, default=dict)
    comparison_status: Mapped[str] = mapped_column(String(30), default="undetermined", index=True)
    comparison_confidence: Mapped[float] = mapped_column(Numeric(5, 4), default=0)
    comparison_justification: Mapped[str] = mapped_column(Text, default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Radar 2.0 (nulos em descobertas antigas até a próxima observação).
    segment_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    novelty_kind: Mapped[str | None] = mapped_column(String(30), nullable=True)
    source_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relevance_score: Mapped[float | None] = mapped_column(Numeric(5, 1), nullable=True)
    relevance_reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Equivalência com o melhor item nosso: confirmed | possible | incompatible (nulo = sem item técnico comparável).
    equivalence_level: Mapped[str | None] = mapped_column(String(30), nullable=True)


class RadarMarketProfile(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Perfil de mercado derivado do catálogo próprio publicado; um por organização."""
    __tablename__ = "radar_market_profiles"
    __table_args__ = (UniqueConstraint("organization_id", name="uq_radar_market_profile_org"),)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[str] = mapped_column(String(24), default="")
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    excluded: Mapped[list] = mapped_column(JSON, default=list)
    query_cursor: Mapped[int] = mapped_column(Integer, default=0)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class RadarEvidence(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_evidence"
    __table_args__ = (
        UniqueConstraint("organization_id", "product_id", "url", "search_id", name="uq_radar_evidence_product_url_search"),
        Index("ix_radar_evidence_org_search", "organization_id", "search_id"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("radar_products.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("radar_sources.id", ondelete="RESTRICT"), index=True)
    search_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("radar_searches.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(String(1500))
    source_company: Mapped[str] = mapped_column(String(240), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RadarMatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_matches"
    __table_args__ = (UniqueConstraint("organization_id", "product_id", name="uq_radar_match_product"),)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("radar_products.id", ondelete="CASCADE"), index=True)
    catalog_item_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    match_type: Mapped[str] = mapped_column(String(30))
    score: Mapped[float] = mapped_column(Numeric(5, 4), default=0)
    justification: Mapped[str] = mapped_column(Text, default="")
    related: Mapped[list] = mapped_column(JSON, default=list)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RadarOpportunity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_opportunities"
    __table_args__ = (
        UniqueConstraint("organization_id", "product_id", name="uq_radar_opportunity_product"),
        CheckConstraint("status IN ('new','analyzing','interesting','quotation','approved','discarded')", name="radar_opportunity_status_allowed"),
        CheckConstraint("priority IN ('low','normal','high','urgent')", name="radar_opportunity_priority_allowed"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("radar_products.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="new", index=True)
    priority: Mapped[str] = mapped_column(String(20), default="normal", index=True)
    responsible_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))


class RadarHistory(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "radar_history"
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("radar_products.id", ondelete="CASCADE"), index=True)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("radar_opportunities.id", ondelete="CASCADE"), nullable=True, index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    event: Mapped[str] = mapped_column(String(80))
    data: Mapped[dict] = mapped_column(JSON, default=dict)


RADAR_MODELS = (RadarSource, RadarSearch, RadarProduct, RadarEvidence, RadarMatch, RadarOpportunity, RadarHistory,
                RadarMarketProfile)
