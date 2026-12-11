"""PRM Intelligence: anexos, contas Microsoft (tokens cifrados), tokens de automação (n8n) e execuções de automação.

Somente aditiva: quatro tabelas novas. Nenhuma tabela ou dado existente é alterado; o downgrade remove só estas.

Revision ID: 20261212_0029
Revises: 20261211_0028
"""
from alembic import op
import sqlalchemy as sa

revision = "20261212_0029"
down_revision = "20261211_0028"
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
        "intelligence_files", *_base("intel_file"), _user("intel_file"),
        sa.Column("conversation_id", sa.Uuid(), sa.ForeignKey("intelligence_conversations.id", name="fk_intel_file_conversation"), nullable=False),
        sa.Column("message_id", sa.Uuid(), sa.ForeignKey("intelligence_messages.id", name="fk_intel_file_message"), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("media_type", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("extracted_text", sa.Text(), nullable=False),
    )
    for column in ("organization_id", "conversation_id", "user_id"):
        op.create_index(f"ix_intelligence_files_{column}", "intelligence_files", [column])

    op.create_table(
        "intelligence_external_accounts", *_base("intel_ext"), _user("intel_ext"),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("account_email", sa.String(320), nullable=False),
        sa.Column("account_name", sa.String(200), nullable=False),
        sa.Column("account_kind", sa.String(20), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=False),
        sa.Column("token_key_id", sa.String(32), nullable=False),
        sa.Column("token_ciphertext", sa.Text(), nullable=False),
        sa.Column("access_expires_at", TZ, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False),
    )
    op.create_index("ix_intelligence_external_accounts_organization_id", "intelligence_external_accounts", ["organization_id"])
    op.create_index("ix_intelligence_external_accounts_user_id", "intelligence_external_accounts", ["user_id"])
    op.create_index("uq_intelligence_external_accounts_user_provider", "intelligence_external_accounts", ["user_id", "provider"], unique=True)

    op.create_table(
        "intelligence_service_tokens", *_base("intel_tok"), _user("intel_tok"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=False),
        sa.Column("revoked_at", TZ, nullable=True),
        sa.Column("last_used_at", TZ, nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_intelligence_service_tokens_token_hash"),
    )
    op.create_index("ix_intelligence_service_tokens_organization_id", "intelligence_service_tokens", ["organization_id"])
    op.create_index("ix_intelligence_service_tokens_user_id", "intelligence_service_tokens", ["user_id"])

    op.create_table(
        "intelligence_automation_runs", *_base("intel_run"), _user("intel_run"),
        sa.Column("token_id", sa.Uuid(), sa.ForeignKey("intelligence_service_tokens.id", name="fk_intel_run_token"), nullable=False),
        sa.Column("endpoint", sa.String(80), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
    )
    for column in ("organization_id", "token_id", "user_id"):
        op.create_index(f"ix_intelligence_automation_runs_{column}", "intelligence_automation_runs", [column])
    op.create_index("uq_intelligence_automation_runs_token_key", "intelligence_automation_runs", ["token_id", "idempotency_key"], unique=True)


def downgrade():
    op.drop_table("intelligence_automation_runs")
    op.drop_table("intelligence_service_tokens")
    op.drop_table("intelligence_external_accounts")
    op.drop_table("intelligence_files")
