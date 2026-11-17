"""Product Radar: sources, searches, discoveries, evidence, matches and opportunities.

Revision ID: 20261103_0020
Revises: 20261028_0019
"""
from alembic import op
import sqlalchemy as sa

revision = "20261103_0020"
down_revision = "20261028_0019"
branch_labels = None
depends_on = None


def _base(name):
    return [sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table("radar_sources", *_base("radar_sources"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False), sa.Column("base_url", sa.String(1000), nullable=False),
        sa.Column("source_type", sa.String(30), nullable=False, server_default="configured_site"),
        sa.Column("region", sa.String(100), nullable=False, server_default="Brasil"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("rate_limit_seconds", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("config", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("source_type IN ('configured_site', 'brave')", name="ck_radar_sources_radar_source_type_allowed"),
        sa.UniqueConstraint("organization_id", "base_url", name="uq_radar_source_org_url"))
    op.create_index("ix_radar_sources_organization_id", "radar_sources", ["organization_id"])
    op.create_index("ix_radar_sources_active", "radar_sources", ["active"])

    op.create_table("radar_searches", *_base("radar_searches"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("query_hash", sa.String(64), nullable=False), sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("criteria", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("max_products", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("metrics", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("started_at", sa.DateTime(timezone=True)), sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('queued','running','completed','failed','cancelled')", name="ck_radar_searches_radar_search_status_allowed"))
    op.create_index("ix_radar_searches_organization_id", "radar_searches", ["organization_id"])
    op.create_index("ix_radar_searches_query_hash", "radar_searches", ["query_hash"])
    op.create_index("ix_radar_search_org_status_created", "radar_searches", ["organization_id", "status", "created_at"])
    op.create_index("uq_radar_active_query", "radar_searches", ["organization_id", "query_hash"], unique=True,
                    postgresql_where=sa.text("status IN ('queued','running')"))

    op.create_table("radar_products", *_base("radar_products"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("canonical_key", sa.String(64), nullable=False), sa.Column("title", sa.String(500), nullable=False),
        sa.Column("brand", sa.String(200), nullable=False, server_default=""), sa.Column("manufacturer", sa.String(200), nullable=False, server_default=""),
        sa.Column("model", sa.String(240), nullable=False, server_default=""), sa.Column("part_number", sa.String(240), nullable=False, server_default=""),
        sa.Column("category", sa.String(240), nullable=False, server_default=""), sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("image_url", sa.String(1500), nullable=False, server_default=""), sa.Column("source_company", sa.String(240), nullable=False, server_default=""),
        sa.Column("source_url", sa.String(1500), nullable=False), sa.Column("price", sa.Numeric(18,4)),
        sa.Column("currency", sa.String(10), nullable=False, server_default="BRL"),
        sa.Column("specifications", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("comparison_status", sa.String(30), nullable=False, server_default="undetermined"),
        sa.Column("comparison_confidence", sa.Numeric(5,4), nullable=False, server_default="0"),
        sa.Column("comparison_justification", sa.Text(), nullable=False, server_default=""),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False), sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("comparison_status IN ('registered','possible_duplicate','equivalent','potential_novelty','undetermined')", name="ck_radar_products_radar_product_comparison_allowed"),
        sa.UniqueConstraint("organization_id", "canonical_key", name="uq_radar_product_org_key"))
    op.create_index("ix_radar_products_organization_id", "radar_products", ["organization_id"])
    op.create_index("ix_radar_product_org_status_seen", "radar_products", ["organization_id", "comparison_status", "last_seen_at"])
    # The worker looks up the product of every extracted page by URL (deduplication).
    op.create_index("ix_radar_product_org_source_url", "radar_products", ["organization_id", "source_url"])

    op.create_table("radar_evidence", *_base("radar_evidence"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Uuid(), sa.ForeignKey("radar_products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Uuid(), sa.ForeignKey("radar_sources.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("search_id", sa.Uuid(), sa.ForeignKey("radar_searches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.String(1500), nullable=False), sa.Column("source_company", sa.String(240), nullable=False, server_default=""),
        sa.Column("payload", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False), sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "product_id", "url", "search_id", name="uq_radar_evidence_product_url_search"))
    for column in ("organization_id", "product_id", "source_id", "search_id"):
        op.create_index(f"ix_radar_evidence_{column}", "radar_evidence", [column])
    op.create_index("ix_radar_evidence_org_search", "radar_evidence", ["organization_id", "search_id"])

    op.create_table("radar_matches", *_base("radar_matches"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Uuid(), sa.ForeignKey("radar_products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("catalog_item_id", sa.Uuid()), sa.Column("match_type", sa.String(30), nullable=False),
        sa.Column("score", sa.Numeric(5,4), nullable=False, server_default="0"), sa.Column("justification", sa.Text(), nullable=False, server_default=""),
        sa.Column("related", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")), sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "product_id", name="uq_radar_match_product"))
    op.create_index("ix_radar_matches_organization_id", "radar_matches", ["organization_id"])
    op.create_index("ix_radar_matches_product_id", "radar_matches", ["product_id"])

    op.create_table("radar_opportunities", *_base("radar_opportunities"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Uuid(), sa.ForeignKey("radar_products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="new"), sa.Column("priority", sa.String(20), nullable=False, server_default="normal"),
        sa.Column("responsible_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")), sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("updated_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.CheckConstraint("status IN ('new','analyzing','interesting','quotation','approved','discarded')", name="ck_radar_opportunities_radar_opportunity_status_allowed"),
        sa.CheckConstraint("priority IN ('low','normal','high','urgent')", name="ck_radar_opportunities_radar_opportunity_priority_allowed"),
        sa.UniqueConstraint("organization_id", "product_id", name="uq_radar_opportunity_product"))
    for column in ("organization_id", "product_id", "responsible_user_id", "status", "priority"):
        op.create_index(f"ix_radar_opportunities_{column}", "radar_opportunities", [column])

    op.create_table("radar_history", *_base("radar_history"),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Uuid(), sa.ForeignKey("radar_products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("opportunity_id", sa.Uuid(), sa.ForeignKey("radar_opportunities.id", ondelete="CASCADE")),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("event", sa.String(80), nullable=False), sa.Column("data", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")))
    for column in ("organization_id", "product_id", "opportunity_id"):
        op.create_index(f"ix_radar_history_{column}", "radar_history", [column])


def downgrade():
    for table in ("radar_history", "radar_opportunities", "radar_matches", "radar_evidence", "radar_products", "radar_searches", "radar_sources"):
        op.drop_table(table)
