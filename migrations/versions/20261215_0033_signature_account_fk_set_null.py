"""Ajusta fk_intel_sig_account_id para ON DELETE SET NULL em intelligence_email_signatures.

Evita ForeignKeyViolation no PostgreSQL quando o funcionário desconecta a conta Microsoft,
preservando a assinatura salva e vinculada ao account_email original.

Revision ID: 20261215_0033
Revises: 20261215_0032
"""
from alembic import op

revision = "20261215_0033"
down_revision = "20261215_0032"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("intelligence_email_signatures") as batch_op:
        batch_op.drop_constraint("fk_intel_sig_account_id", type_="foreignkey")
        batch_op.create_foreign_key(
            "fk_intel_sig_account_id",
            "intelligence_external_accounts",
            ["account_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade():
    with op.batch_alter_table("intelligence_email_signatures") as batch_op:
        batch_op.drop_constraint("fk_intel_sig_account_id", type_="foreignkey")
        batch_op.create_foreign_key(
            "fk_intel_sig_account_id",
            "intelligence_external_accounts",
            ["account_id"],
            ["id"],
        )
