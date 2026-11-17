"""Explicit atomic publication pointer for revised comparison runs."""
from alembic import op
import sqlalchemy as sa

revision = "20261106_0024"
down_revision = "20261105_0023"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("cmp_publication",
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("cmp_runs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False))


def downgrade():
    op.drop_table("cmp_publication")
