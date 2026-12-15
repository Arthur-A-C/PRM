"""PRM Intelligence: assinaturas individuais de e-mail e ativos inline (cid).

Somente aditiva: duas tabelas novas. Nenhuma tabela ou dado existente é alterado; o downgrade remove só estas.

Revision ID: 20261215_0032
Revises: 20261214_0031
"""
from alembic import op
import sqlalchemy as sa

revision = "20261215_0032"
down_revision = "20261214_0031"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def _base(prefix):
    return [sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", name=f"fk_{prefix}_organization"), nullable=False),
            sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table(
        "intelligence_email_signatures",
        *_base("intel_sig"),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", name="fk_intel_sig_user_id"), nullable=False),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("intelligence_external_accounts.id", name="fk_intel_sig_account_id"), nullable=True),
        sa.Column("account_email", sa.String(320), nullable=False, server_default=""),
        sa.Column("company_label", sa.String(120), nullable=False, server_default=""),
        sa.Column("name", sa.String(160), nullable=False, server_default="Principal"),
        sa.Column("html_body", sa.Text(), nullable=False, server_default=""),
        sa.Column("text_body", sa.Text(), nullable=False, server_default=""),
        sa.Column("use_for_new", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("use_for_replies", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("auto_include", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("source_kind", sa.String(30), nullable=False, server_default="manual"),
        sa.Column("source_message_ref", sa.String(160), nullable=False, server_default=""),
        sa.Column("marker_token", sa.String(64), nullable=False, server_default=""),
    )
    op.create_index("ix_intelligence_email_signatures_organization_id", "intelligence_email_signatures", ["organization_id"])
    op.create_index("ix_intelligence_email_signatures_user_id", "intelligence_email_signatures", ["user_id"])
    op.create_index("ix_intelligence_email_signatures_account_id", "intelligence_email_signatures", ["account_id"])
    op.create_index("ix_intelligence_email_sigs_user_acct", "intelligence_email_signatures", ["user_id", "account_email"])

    op.create_table(
        "intelligence_email_signature_assets",
        *_base("intel_sig_asset"),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", name="fk_intel_sig_asset_user_id"), nullable=False),
        sa.Column("signature_id", sa.Uuid(), sa.ForeignKey("intelligence_email_signatures.id", name="fk_intel_sig_asset_signature", ondelete="CASCADE"), nullable=False),
        sa.Column("content_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("content_base64", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("is_inline", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index("ix_intelligence_email_signature_assets_organization_id", "intelligence_email_signature_assets", ["organization_id"])
    op.create_index("ix_intelligence_email_signature_assets_user_id", "intelligence_email_signature_assets", ["user_id"])
    op.create_index("ix_intelligence_email_signature_assets_signature_id", "intelligence_email_signature_assets", ["signature_id"])
    op.create_index("ix_intelligence_email_sig_assets_sig", "intelligence_email_signature_assets", ["signature_id"])


def downgrade():
    op.drop_index("ix_intelligence_email_sig_assets_sig", table_name="intelligence_email_signature_assets")
    op.drop_index("ix_intelligence_email_signature_assets_signature_id", table_name="intelligence_email_signature_assets")
    op.drop_index("ix_intelligence_email_signature_assets_user_id", table_name="intelligence_email_signature_assets")
    op.drop_index("ix_intelligence_email_signature_assets_organization_id", table_name="intelligence_email_signature_assets")
    op.drop_table("intelligence_email_signature_assets")

    op.drop_index("ix_intelligence_email_sigs_user_acct", table_name="intelligence_email_signatures")
    op.drop_index("ix_intelligence_email_signatures_account_id", table_name="intelligence_email_signatures")
    op.drop_index("ix_intelligence_email_signatures_user_id", table_name="intelligence_email_signatures")
    op.drop_index("ix_intelligence_email_signatures_organization_id", table_name="intelligence_email_signatures")
    op.drop_table("intelligence_email_signatures")
