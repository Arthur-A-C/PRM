"""Radar 2.0: perfil de mercado, novidade/ranking por produto e sites descobertos automaticamente.

Aditiva: colunas novas são anuláveis (sem reescrita de linhas existentes); a restrição de tipo de fonte só é
ampliada ('discovered'). Downgrade remove apenas o que esta revisão criou.

Revision ID: 20261104_0021
Revises: 20261103_0020
"""
from alembic import op
import sqlalchemy as sa

revision = "20261104_0021"
down_revision = "20261103_0020"
branch_labels = None
depends_on = None

# Mesmo caminho de nomes da 0020 (a convenção do metadata prefixa o nome): o nome real no banco é
# ck_radar_sources_ck_radar_sources_radar_source_type_allowed.
SOURCE_CHECK = "ck_radar_sources_radar_source_type_allowed"


def upgrade():
    with op.batch_alter_table("radar_products") as table:
        table.add_column(sa.Column("segment_key", sa.String(120), nullable=True))
        table.add_column(sa.Column("novelty_kind", sa.String(30), nullable=True))
        table.add_column(sa.Column("source_count", sa.Integer(), nullable=True))
        table.add_column(sa.Column("relevance_score", sa.Numeric(5, 1), nullable=True))
        table.add_column(sa.Column("relevance_reasons", sa.JSON(), nullable=True))
    op.create_index("ix_radar_product_org_relevance", "radar_products", ["organization_id", "relevance_score"])

    with op.batch_alter_table("radar_sources") as table:
        table.drop_constraint(SOURCE_CHECK, type_="check")
        table.create_check_constraint(SOURCE_CHECK, "source_type IN ('configured_site', 'brave', 'discovered')")

    op.create_table("radar_market_profiles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.String(24), nullable=False, server_default=""),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("excluded", sa.JSON(), nullable=False),
        sa.Column("query_cursor", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("organization_id", name="uq_radar_market_profile_org"))
    op.create_index("ix_radar_market_profiles_organization_id", "radar_market_profiles", ["organization_id"])


def downgrade():
    op.drop_index("ix_radar_market_profiles_organization_id", table_name="radar_market_profiles")
    op.drop_table("radar_market_profiles")
    # Fontes descobertas só existem a partir desta revisão; sem removê-las a restrição antiga não volta.
    op.execute("DELETE FROM radar_sources WHERE source_type = 'discovered' AND NOT EXISTS "
               "(SELECT 1 FROM radar_evidence e WHERE e.source_id = radar_sources.id)")
    op.execute("UPDATE radar_sources SET source_type = 'brave' WHERE source_type = 'discovered'")
    with op.batch_alter_table("radar_sources") as table:
        table.drop_constraint(SOURCE_CHECK, type_="check")
        table.create_check_constraint(SOURCE_CHECK, "source_type IN ('configured_site', 'brave')")
    op.drop_index("ix_radar_product_org_relevance", table_name="radar_products")
    with op.batch_alter_table("radar_products") as table:
        for column in ("relevance_reasons", "relevance_score", "source_count", "novelty_kind", "segment_key"):
            table.drop_column(column)
