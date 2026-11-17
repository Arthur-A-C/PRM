"""Comparação de catálogos próprios (Portwell, Choice) × concorrentes (Eco, Dimensional).

Entidades separadas: fonte, versão importada, variante, observação técnica, oferta comercial, execução, par comparado,
cobertura por registro e decisão humana de revisão. Tabelas aditivas; nada aqui altera o catálogo publicado.
"""
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class CmpSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "cmp_sources"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_cmp_source_org_code"),
                      CheckConstraint("kind IN ('own','external')", name="cmp_source_kind_allowed"))
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(40))            # portwell, choice, eco, dimensional
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(10))
    adapter: Mapped[str] = mapped_column(String(60))


class CmpImport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Uma versão importada de uma fonte. ``content_key`` = hash do arquivo + versão das regras (idempotência)."""
    __tablename__ = "cmp_imports"
    __table_args__ = (UniqueConstraint("organization_id", "source_id", "content_key", name="uq_cmp_import_content"),
                      CheckConstraint("status IN ('staging','active','superseded','failed')", name="cmp_import_status_allowed"))
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_sources.id", ondelete="CASCADE"), index=True)
    file_name: Mapped[str] = mapped_column(String(300))
    file_sha256: Mapped[str] = mapped_column(String(64))
    rule_version: Mapped[str] = mapped_column(String(80))
    content_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="staging", index=True)
    counts: Mapped[dict] = mapped_column(JSON, default=dict)          # lidos, aceitos, rejeitados, observações, ofertas
    diagnostics: Mapped[dict] = mapped_column(JSON, default=dict)     # manifesto, cabeçalhos, alertas de qualidade
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CmpRejection(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "cmp_rejections"
    import_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_imports.id", ondelete="CASCADE"), index=True)
    logical_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str] = mapped_column(String(300))
    raw: Mapped[dict] = mapped_column(JSON, default=dict)


class CmpVariant(UUIDPrimaryKeyMixin, Base):
    """Produto/variante de uma versão importada. ``local_key`` é a identidade local (empresa:ID, eco:CÓDIGO, dimensional:SKU)."""
    __tablename__ = "cmp_variants"
    __table_args__ = (UniqueConstraint("import_id", "local_key", name="uq_cmp_variant_import_key"),
                      Index("ix_cmp_variant_org_family", "organization_id", "family"),
                      Index("ix_cmp_variant_org_key", "organization_id", "local_key"))
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    import_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_imports.id", ondelete="CASCADE"), index=True)
    source_code: Mapped[str] = mapped_column(String(40), index=True)
    local_key: Mapped[str] = mapped_column(String(120))
    logical_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    brand: Mapped[str] = mapped_column(String(200), default="")             # marca/vendedor declarado na fonte
    manufacturer: Mapped[str] = mapped_column(String(200), default="")      # fabricante (somente quando há evidência)
    manufacturer_status: Mapped[str] = mapped_column(String(40), default="nao_confirmado")
    model_candidates: Mapped[list] = mapped_column(JSON, default=list)      # códigos candidatos (nunca MPN validado)
    ean: Mapped[str] = mapped_column(String(40), default="")
    ean_status: Mapped[str] = mapped_column(String(30), default="ausente")
    family: Mapped[str] = mapped_column(String(80), default="", index=True)
    subtype: Mapped[str] = mapped_column(String(80), default="")
    role: Mapped[str] = mapped_column(String(40), default="")
    domain: Mapped[str] = mapped_column(String(60), default="")
    classification_rule: Mapped[str] = mapped_column(String(300), default="")
    category: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    flags: Mapped[dict] = mapped_column(JSON, default=dict)                 # teste, fora_comercial, conflito de EAN, sem especificação…
    description: Mapped[str] = mapped_column(Text, default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)


class CmpObservation(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "cmp_observations"
    __table_args__ = (Index("ix_cmp_observation_variant", "variant_id"),)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_variants.id", ondelete="CASCADE"))
    import_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_imports.id", ondelete="CASCADE"), index=True)
    attribute: Mapped[str] = mapped_column(String(120), default="")          # chave canônica (vazia = não mapeada)
    raw_name: Mapped[str] = mapped_column(String(300), default="")
    raw_value: Mapped[str] = mapped_column(Text, default="")
    normalized: Mapped[str] = mapped_column(Text, default="")
    unit: Mapped[str] = mapped_column(String(40), default="")
    scope: Mapped[str] = mapped_column(String(80), default="nao_declarado")
    state: Mapped[str] = mapped_column(String(40), default="observado")      # ativo, inativo, conflito, residual…
    rule: Mapped[str] = mapped_column(String(120), default="")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)                # arquivo, linha lógica, coluna, trecho literal


class CmpOffer(UUIDPrimaryKeyMixin, Base):
    """Condição comercial observada. Preço em Decimal; zero nunca vira preço."""
    __tablename__ = "cmp_offers"
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_variants.id", ondelete="CASCADE"), index=True)
    import_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_imports.id", ondelete="CASCADE"), index=True)
    condition: Mapped[str] = mapped_column(String(40))          # regular, promocional, pix, cartao, atual, lista
    price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    price_raw: Mapped[str] = mapped_column(String(60), default="")
    price_status: Mapped[str] = mapped_column(String(40), default="ausente")
    currency: Mapped[str] = mapped_column(String(10), default="")          # vazio = moeda não confirmada
    availability: Mapped[str] = mapped_column(String(40), default="")
    availability_raw: Mapped[str] = mapped_column(String(200), default="")
    stock_raw: Mapped[str] = mapped_column(String(60), default="")
    stock_reliable: Mapped[bool] = mapped_column(Boolean, default=False)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sale_unit: Mapped[str] = mapped_column(String(60), default="")
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)            # preço oculto: só gestores
    blocks: Mapped[list] = mapped_column(JSON, default=list)                # motivos que impedem comparação


class CmpRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "cmp_runs"
    __table_args__ = (CheckConstraint("status IN ('running','completed','failed')", name="cmp_run_status_allowed"),)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="running")
    rule_version: Mapped[str] = mapped_column(String(120))
    imports: Mapped[dict] = mapped_column(JSON, default=dict)                # fonte -> import_id/sha/versão
    counts: Mapped[dict] = mapped_column(JSON, default=dict)
    profiles: Mapped[dict] = mapped_column(JSON, default=dict)               # matriz de perfis versionada usada
    report_path: Mapped[str] = mapped_column(Text, default="")
    duration_seconds: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")


class CmpPair(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "cmp_pairs"
    __table_args__ = (UniqueConstraint("run_id", "external_variant_id", "own_variant_id", name="uq_cmp_pair_run"),
                      Index("ix_cmp_pair_run_decision", "run_id", "decision"),
                      Index("ix_cmp_pair_run_own", "run_id", "own_variant_id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_runs.id", ondelete="CASCADE"), index=True)
    external_variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_variants.id", ondelete="CASCADE"), index=True)
    own_variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_variants.id", ondelete="CASCADE"))
    external_key: Mapped[str] = mapped_column(String(120))
    own_key: Mapped[str] = mapped_column(String(120))
    external_source: Mapped[str] = mapped_column(String(40))
    own_source: Mapped[str] = mapped_column(String(40))
    family: Mapped[str] = mapped_column(String(80), default="")
    retrieval: Mapped[list] = mapped_column(JSON, default=list)               # chaves que recuperaram o par
    decision: Mapped[str] = mapped_column(String(40))
    decision_source: Mapped[str] = mapped_column(String(20), default="regra")  # regra | revisao
    reason: Mapped[str] = mapped_column(Text, default="")
    requirements: Mapped[list] = mapped_column(JSON, default=list)            # por atributo: nosso, deles, resultado, evidências
    identity: Mapped[dict] = mapped_column(JSON, default=dict)
    price: Mapped[dict] = mapped_column(JSON, default=dict)                   # elegível, motivos, delta (%)
    rank: Mapped[int] = mapped_column(Integer, default=0)


class CmpCoverage(UUIDPrimaryKeyMixin, Base):
    """Uma linha por registro (externo ou próprio) e execução, com estado final mutuamente exclusivo."""
    __tablename__ = "cmp_coverage"
    __table_args__ = (UniqueConstraint("run_id", "variant_id", name="uq_cmp_coverage_run_variant"),
                      Index("ix_cmp_coverage_run_dir_state", "run_id", "direction", "state"),
                      Index("ix_cmp_coverage_run_family", "run_id", "family"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_runs.id", ondelete="CASCADE"), index=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_variants.id", ondelete="CASCADE"))
    direction: Mapped[str] = mapped_column(String(10))       # externo | proprio
    source_code: Mapped[str] = mapped_column(String(40))
    local_key: Mapped[str] = mapped_column(String(120))
    family: Mapped[str] = mapped_column(String(80), default="")
    state: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text, default="")
    by_counterpart: Mapped[dict] = mapped_column(JSON, default=dict)          # resultado separado por empresa contraposta
    pairs: Mapped[int] = mapped_column(Integer, default=0)
    indicators: Mapped[dict] = mapped_column(JSON, default=dict)              # pesquisado, com candidato, elegível a preço…


class CmpReview(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Decisão humana por par de identidades estáveis; prevalece sobre a regra em todas as execuções seguintes."""
    __tablename__ = "cmp_reviews"
    __table_args__ = (Index("ix_cmp_review_pair", "organization_id", "external_key", "own_key"),
                      CheckConstraint("decision IN ('mesmo_item','alternativa_validada','rejeitado')", name="cmp_review_decision_allowed"))
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    external_key: Mapped[str] = mapped_column(String(120))
    own_key: Mapped[str] = mapped_column(String(120))
    decision: Mapped[str] = mapped_column(String(30))
    justification: Mapped[str] = mapped_column(Text)
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cmp_runs.id", ondelete="SET NULL"), nullable=True)
    pair_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)


class CmpIssue(UUIDPrimaryKeyMixin, Base):
    """Dado faltante, incorreto ou não verificado de um registro, a conferir na origem (uma linha por registro e problema)."""
    __tablename__ = "cmp_issues"
    __table_args__ = (Index("ix_cmp_issue_run_code", "run_id", "code"),
                      Index("ix_cmp_issue_run_source", "run_id", "source_code", "severity"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_runs.id", ondelete="CASCADE"), index=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_variants.id", ondelete="CASCADE"), index=True)
    local_key: Mapped[str] = mapped_column(String(120))
    side: Mapped[str] = mapped_column(String(10))                 # externo | proprio
    source_code: Mapped[str] = mapped_column(String(40))
    family: Mapped[str] = mapped_column(String(80), default="")
    code: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(30))             # incorreto, faltante, nao_verificado, corrigido, pacote
    severity: Mapped[str] = mapped_column(String(20))             # alta, media, baixa
    label: Mapped[str] = mapped_column(String(300), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    action: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)


class CmpPublication(Base):
    __tablename__ = "cmp_publication"
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cmp_runs.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


CMP_MODELS = (CmpSource, CmpImport, CmpRejection, CmpVariant, CmpObservation, CmpOffer, CmpRun, CmpPair, CmpCoverage, CmpReview, CmpIssue, CmpPublication)
