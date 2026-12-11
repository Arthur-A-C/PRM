"""PRM Intelligence: conversas, mensagens e ações da IA.

Somente aditiva: três tabelas novas, nenhuma coluna ou dado existente é alterado. A versão anterior do PRM
continua funcionando com o banco migrado (ignora as tabelas novas). O downgrade remove apenas essas tabelas.

Revision ID: 20261211_0028
Revises: 20261126_0027
"""
from alembic import op
import sqlalchemy as sa

revision = "20261211_0028"
down_revision = "20261126_0027"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def _stamps():
    return [sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table(
        "intelligence_conversations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name="fk_intel_conv_organization"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", name="fk_intel_conv_user"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("archived_at", TZ, nullable=True),
        *_stamps(),
    )
    op.create_index("ix_intelligence_conversations_organization_id", "intelligence_conversations", ["organization_id"])
    op.create_index("ix_intelligence_conversations_user_id", "intelligence_conversations", ["user_id"])
    op.create_index("ix_intelligence_conversations_user_updated", "intelligence_conversations", ["user_id", "updated_at"])

    op.create_table(
        "intelligence_messages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name="fk_intel_mess_organization"), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), sa.ForeignKey("intelligence_conversations.id", name="fk_intel_mess_conversation"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", name="fk_intel_mess_user"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        *_stamps(),
    )
    for column in ("organization_id", "conversation_id", "user_id"):
        op.create_index(f"ix_intelligence_messages_{column}", "intelligence_messages", [column])
    op.create_index("ix_intelligence_messages_conversation_seq", "intelligence_messages", ["conversation_id", "seq"])

    op.create_table(
        "intelligence_actions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name="fk_intel_acti_organization"), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), sa.ForeignKey("intelligence_conversations.id", name="fk_intel_acti_conversation"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", name="fk_intel_acti_user"), nullable=False),
        sa.Column("tool", sa.String(80), nullable=False),
        sa.Column("risk", sa.String(20), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("params_hash", sa.String(64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("expires_at", TZ, nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        *_stamps(),
    )
    for column in ("organization_id", "conversation_id", "user_id", "status"):
        op.create_index(f"ix_intelligence_actions_{column}", "intelligence_actions", [column])
    op.create_index("ix_intelligence_actions_user_created", "intelligence_actions", ["user_id", "created_at"])


def downgrade():
    op.drop_table("intelligence_actions")
    op.drop_table("intelligence_messages")
    op.drop_table("intelligence_conversations")
