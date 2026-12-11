"""PRM Intelligence: memória individual persistente e vínculo de sincronização Planner ↔ Outlook.

Somente aditiva: duas tabelas novas. Nenhuma tabela ou dado existente é alterado; o downgrade remove só estas.

Revision ID: 20261212_0030
Revises: 20261212_0029
"""
from alembic import op
import sqlalchemy as sa

revision = "20261212_0030"
down_revision = "20261212_0029"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def _base(prefix):
    return [sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name=f"fk_{prefix}_organization"), nullable=False),
            sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now())]


def _user(prefix):
    return sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", name=f"fk_{prefix}_user"), nullable=False)


def upgrade():
    op.create_table(
        "intelligence_memories", *_base("intel_mem"), _user("intel_mem"),
        sa.Column("category", sa.String(40), nullable=False, server_default="contexto"),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("keywords", sa.Text(), nullable=False, server_default=""),
        sa.Column("source_conversation_id", sa.Uuid(),
                  sa.ForeignKey("intelligence_conversations.id", name="fk_intel_mem_conversation"), nullable=True),
        sa.Column("archived_at", TZ, nullable=True),
    )
    op.create_index("ix_intelligence_memories_organization_id", "intelligence_memories", ["organization_id"])
    op.create_index("ix_intelligence_memories_user_id", "intelligence_memories", ["user_id"])
    op.create_index("ix_intelligence_memories_user_active", "intelligence_memories", ["user_id", "archived_at"])

    op.create_table(
        "intelligence_calendar_links", *_base("intel_cal"), _user("intel_cal"),
        sa.Column("meeting_id", sa.Uuid(), sa.ForeignKey("meetings.id", name="fk_intel_cal_meeting"), nullable=False),
        sa.Column("activity_id", sa.Uuid(), sa.ForeignKey("activities.id", name="fk_intel_cal_activity"), nullable=True),
        sa.Column("provider", sa.String(30), nullable=False, server_default="microsoft"),
        sa.Column("external_event_id", sa.String(400), nullable=False, server_default=""),
        sa.Column("external_web_link", sa.Text(), nullable=False, server_default=""),
        sa.Column("teams_join_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("sync_status", sa.String(20), nullable=False, server_default="synced"),
        sa.Column("last_synced_at", TZ, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
    )
    op.create_index("ix_intelligence_calendar_links_organization_id", "intelligence_calendar_links", ["organization_id"])
    op.create_index("ix_intelligence_calendar_links_user_id", "intelligence_calendar_links", ["user_id"])
    op.create_index("ix_intelligence_calendar_links_meeting_id", "intelligence_calendar_links", ["meeting_id"])
    op.create_index("uq_intelligence_cal_links_user_meeting", "intelligence_calendar_links", ["user_id", "provider", "meeting_id"], unique=True)
    op.create_index("ix_intelligence_cal_links_ext", "intelligence_calendar_links", ["user_id", "provider", "external_event_id"])


def downgrade():
    op.drop_table("intelligence_calendar_links")
    op.drop_table("intelligence_memories")
