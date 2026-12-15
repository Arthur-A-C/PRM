"""PRM Intelligence proativo contínuo: cursor incremental do Outlook, threads enviadas,
conversas espontâneas, privacidade de eventos confidenciais e preferências de resumo/pendência.

Somente aditiva: cria duas tabelas e acrescenta colunas opcionais/com padrão seguro.

Revision ID: 20261215_0034
Revises: 20261215_0033
"""
from alembic import op
import sqlalchemy as sa

revision = "20261215_0034"
down_revision = "20261215_0033"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def _base(prefix):
    return [
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name=f"fk_{prefix}_organization"), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
    ]


def _user(prefix, col="user_id", nullable=False):
    return sa.Column(col, sa.Uuid(), sa.ForeignKey("users.id", name=f"fk_{prefix}_{col}"), nullable=nullable)


def upgrade():
    with op.batch_alter_table("intelligence_events") as batch_op:
        batch_op.add_column(sa.Column("conversation_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("is_confidential", sa.Boolean(), nullable=False, server_default=sa.text("false")))
        batch_op.add_column(sa.Column("ai_cost_usd", sa.Float(), nullable=True))
        batch_op.create_foreign_key(
            "fk_intel_evt_conversation_id",
            "intelligence_conversations",
            ["conversation_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_intelligence_events_conversation_id", ["conversation_id"])

    with op.batch_alter_table("intelligence_user_preferences") as batch_op:
        batch_op.add_column(sa.Column("outlook_monitoring_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")))
        batch_op.add_column(sa.Column("unanswered_followup_days", sa.Integer(), nullable=False, server_default="4"))
        batch_op.add_column(sa.Column("daily_briefing_hour", sa.String(5), nullable=False, server_default="08:30"))

    op.create_table(
        "intelligence_outlook_sync_state",
        *_base("intel_ms_sync"),
        _user("intel_ms_sync"),
        sa.Column("account_email", sa.String(320), nullable=False, server_default=""),
        sa.Column("inbox_delta_link", sa.Text(), nullable=False, server_default=""),
        sa.Column("sent_delta_link", sa.Text(), nullable=False, server_default=""),
        sa.Column("inbox_last_received_at", TZ, nullable=True),
        sa.Column("sent_last_at", TZ, nullable=True),
        sa.Column("last_sync_at", TZ, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
    )
    op.create_index("ix_intelligence_outlook_sync_state_organization_id", "intelligence_outlook_sync_state", ["organization_id"])
    op.create_index("ix_intelligence_outlook_sync_state_user_id", "intelligence_outlook_sync_state", ["user_id"])
    op.create_index("uq_intel_ms_sync_user_acct", "intelligence_outlook_sync_state", ["user_id", "account_email"], unique=True)

    op.create_table(
        "intelligence_tracked_threads",
        *_base("intel_trk"),
        _user("intel_trk"),
        sa.Column("account_email", sa.String(320), nullable=False, server_default=""),
        sa.Column("conversation_id_ext", sa.String(400), nullable=False, server_default=""),
        sa.Column("internet_message_id", sa.String(400), nullable=False, server_default=""),
        sa.Column("sent_message_id", sa.String(400), nullable=False),
        sa.Column("subject", sa.String(300), nullable=False, server_default=""),
        sa.Column("recipients_json", sa.JSON(), nullable=False),
        sa.Column("sent_at", TZ, nullable=False),
        sa.Column("supplier_id", sa.Uuid(), sa.ForeignKey("suppliers.id", name="fk_intel_trk_supplier_id", ondelete="SET NULL"), nullable=True),
        sa.Column("supplier_name", sa.String(200), nullable=False, server_default=""),
        sa.Column("has_reply", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("last_reply_at", TZ, nullable=True),
        sa.Column("last_reply_message_id", sa.String(400), nullable=False, server_default=""),
        sa.Column("reply_kind", sa.String(40), nullable=False, server_default=""),
        sa.Column("followup_notified_at", TZ, nullable=True),
        sa.Column("is_confidential", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index("ix_intelligence_tracked_threads_organization_id", "intelligence_tracked_threads", ["organization_id"])
    op.create_index("ix_intelligence_tracked_threads_user_id", "intelligence_tracked_threads", ["user_id"])
    op.create_index("ix_intelligence_tracked_threads_conversation_id_ext", "intelligence_tracked_threads", ["conversation_id_ext"])
    op.create_index("ix_intelligence_tracked_threads_internet_message_id", "intelligence_tracked_threads", ["internet_message_id"])
    op.create_index("ix_intelligence_tracked_threads_supplier_id", "intelligence_tracked_threads", ["supplier_id"])
    op.create_index("uq_intel_tracked_user_sent", "intelligence_tracked_threads", ["user_id", "sent_message_id"], unique=True)
    op.create_index("ix_intel_tracked_pending", "intelligence_tracked_threads", ["user_id", "has_reply", "sent_at"])


def downgrade():
    op.drop_index("ix_intel_tracked_pending", table_name="intelligence_tracked_threads")
    op.drop_index("uq_intel_tracked_user_sent", table_name="intelligence_tracked_threads")
    op.drop_index("ix_intelligence_tracked_threads_supplier_id", table_name="intelligence_tracked_threads")
    op.drop_index("ix_intelligence_tracked_threads_internet_message_id", table_name="intelligence_tracked_threads")
    op.drop_index("ix_intelligence_tracked_threads_conversation_id_ext", table_name="intelligence_tracked_threads")
    op.drop_index("ix_intelligence_tracked_threads_user_id", table_name="intelligence_tracked_threads")
    op.drop_index("ix_intelligence_tracked_threads_organization_id", table_name="intelligence_tracked_threads")
    op.drop_table("intelligence_tracked_threads")

    op.drop_index("uq_intel_ms_sync_user_acct", table_name="intelligence_outlook_sync_state")
    op.drop_index("ix_intelligence_outlook_sync_state_user_id", table_name="intelligence_outlook_sync_state")
    op.drop_index("ix_intelligence_outlook_sync_state_organization_id", table_name="intelligence_outlook_sync_state")
    op.drop_table("intelligence_outlook_sync_state")

    with op.batch_alter_table("intelligence_user_preferences") as batch_op:
        batch_op.drop_column("daily_briefing_hour")
        batch_op.drop_column("unanswered_followup_days")
        batch_op.drop_column("outlook_monitoring_enabled")

    with op.batch_alter_table("intelligence_events") as batch_op:
        batch_op.drop_index("ix_intelligence_events_conversation_id")
        batch_op.drop_constraint("fk_intel_evt_conversation_id", type_="foreignkey")
        batch_op.drop_column("ai_cost_usd")
        batch_op.drop_column("is_confidential")
        batch_op.drop_column("conversation_id")
