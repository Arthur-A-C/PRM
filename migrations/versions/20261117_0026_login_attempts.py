"""Registro de tentativas de login (limite contra força bruta compartilhado entre processos e auditoria de acesso).

Só cria uma tabela nova; nada existente é alterado. Linhas com mais de 90 dias são apagadas pela própria aplicação.

Revision ID: 20261117_0026
Revises: 20261110_0025
"""
from alembic import op
import sqlalchemy as sa

revision = "20261117_0026"
down_revision = "20261110_0025"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "login_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("ip", sa.String(64)),
        sa.Column("user_agent", sa.String(200)),
        sa.Column("outcome", sa.String(10), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.CheckConstraint("outcome IN ('success', 'failure', 'blocked')", name="ck_login_attempts_outcome"),
    )
    op.create_index("ix_login_attempts_attempted_at", "login_attempts", ["attempted_at"])
    op.create_index("ix_login_attempts_email_time", "login_attempts", ["email", "attempted_at"])
    op.create_index("ix_login_attempts_ip_time", "login_attempts", ["ip", "attempted_at"])


def downgrade():
    op.drop_table("login_attempts")
