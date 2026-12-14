"""PRM Intelligence: eventos proativos, preferências individuais de agenda e reservas anti-conflito.

Somente aditiva: três tabelas novas. Nenhuma tabela ou dado existente é alterado; o downgrade remove só estas.

Revision ID: 20261214_0031
Revises: 20261212_0030
"""
from alembic import op
import sqlalchemy as sa

revision = "20261214_0031"
down_revision = "20261212_0030"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def _base(prefix):
    return [sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name=f"fk_{prefix}_organization"), nullable=False),
            sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now())]


def _user(prefix, col="user_id", nullable=False):
    return sa.Column(col, sa.Uuid(), sa.ForeignKey("users.id", name=f"fk_{prefix}_{col}"), nullable=nullable)


def upgrade():
    op.create_table(
        "intelligence_events", *_base("intel_evt"), _user("intel_evt"),
        sa.Column("event_type", sa.String(60), nullable=False),
        sa.Column("dedup_key", sa.String(200), nullable=False),
        sa.Column("priority", sa.String(20), nullable=False, server_default="normal"),
        sa.Column("status", sa.String(20), nullable=False, server_default="pendente"),
        sa.Column("snooze_until", TZ, nullable=True),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("source_kind", sa.String(40), nullable=False, server_default=""),
        sa.Column("source_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("source_link", sa.String(400), nullable=False, server_default=""),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("suggested_actions", sa.JSON(), nullable=False),
        sa.Column("ai_enriched", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("read_at", TZ, nullable=True),
    )
    op.create_index("ix_intelligence_events_organization_id", "intelligence_events", ["organization_id"])
    op.create_index("ix_intelligence_events_user_id", "intelligence_events", ["user_id"])
    op.create_index("ix_intelligence_events_event_type", "intelligence_events", ["event_type"])
    op.create_index("uq_intelligence_events_user_dedup", "intelligence_events", ["user_id", "dedup_key"], unique=True)
    op.create_index("ix_intelligence_events_user_status", "intelligence_events", ["user_id", "status", "created_at"])

    op.create_table(
        "intelligence_user_preferences", *_base("intel_pref"), _user("intel_pref"),
        sa.Column("work_start", sa.String(5), nullable=False, server_default="08:00"),
        sa.Column("work_end", sa.String(5), nullable=False, server_default="18:00"),
        sa.Column("work_days", sa.JSON(), nullable=False),
        sa.Column("lunch_start", sa.String(5), nullable=False, server_default="12:00"),
        sa.Column("lunch_end", sa.String(5), nullable=False, server_default="13:00"),
        sa.Column("buffer_minutes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("min_meeting_start", sa.String(5), nullable=True),
        sa.Column("avoid_friday_afternoon", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("preferred_supplier_period", sa.String(20), nullable=False, server_default=""),
        sa.Column("meeting_reminder_minutes", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="America/Sao_Paulo"),
        sa.Column("unavailable_blocks", sa.JSON(), nullable=False),
        sa.Column("proactive_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("quiet_hours_start", sa.String(5), nullable=False, server_default="19:00"),
        sa.Column("quiet_hours_end", sa.String(5), nullable=False, server_default="08:00"),
        sa.Column("max_daily_proactive", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("digest_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("muted_event_types", sa.JSON(), nullable=False),
    )
    op.create_index("ix_intelligence_user_preferences_organization_id", "intelligence_user_preferences", ["organization_id"])
    op.create_index("ix_intelligence_user_preferences_user_id", "intelligence_user_preferences", ["user_id"])
    op.create_index("uq_intelligence_user_prefs_user", "intelligence_user_preferences", ["user_id"], unique=True)

    op.create_table(
        "intelligence_schedule_holds", *_base("intel_hold"),
        _user("intel_hold", col="creator_user_id"),
        _user("intel_hold", col="participant_user_id", nullable=True),
        sa.Column("room_name", sa.String(120), nullable=False, server_default=""),
        sa.Column("start_at", TZ, nullable=False),
        sa.Column("end_at", TZ, nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(160), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("expires_at", TZ, nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_intelligence_schedule_holds_idempotency_key"),
    )
    op.create_index("ix_intelligence_schedule_holds_organization_id", "intelligence_schedule_holds", ["organization_id"])
    op.create_index("ix_intelligence_schedule_holds_creator_user_id", "intelligence_schedule_holds", ["creator_user_id"])
    op.create_index("ix_intelligence_schedule_holds_participant_user_id", "intelligence_schedule_holds", ["participant_user_id"])
    op.create_index("ix_intelligence_schedule_holds_action_id", "intelligence_schedule_holds", ["action_id"])
    op.create_index("ix_intelligence_holds_window", "intelligence_schedule_holds", ["organization_id", "status", "start_at", "end_at"])


def downgrade():
    op.drop_table("intelligence_schedule_holds")
    op.drop_table("intelligence_user_preferences")
    op.drop_table("intelligence_events")
