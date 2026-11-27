"""Central de Segurança: 2FA (TOTP), autenticação incompleta, política por cargo, eventos e autorizações de loja.

Somente aditiva: tabelas novas e colunas opcionais (NULL) em sessions e login_attempts. A versão anterior do PRM
continua funcionando com o banco migrado (ignora as tabelas e colunas novas). Também cria o índice
ix_login_attempts_ip_time, declarado no modelo desde a 0026 mas ausente na migração.

Revision ID: 20261126_0027
Revises: 20261117_0026
"""
from alembic import op
import sqlalchemy as sa

revision = "20261126_0027"
down_revision = "20261117_0026"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def upgrade():
    for name, kind in (("last_seen_at", TZ), ("ip", sa.String(64)), ("user_agent", sa.String(200)),
                       ("mfa_verified", sa.Boolean()), ("reauth_at", TZ), ("reauth_mfa", sa.Boolean()),
                       ("revoked_reason", sa.String(60))):
        op.add_column("sessions", sa.Column(name, kind, nullable=True))
    op.add_column("login_attempts", sa.Column("stage", sa.String(10), nullable=True))
    op.execute("CREATE INDEX IF NOT EXISTS ix_login_attempts_ip_time ON login_attempts (ip, attempted_at)")

    op.create_table(
        "user_mfa",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("key_id", sa.String(32), nullable=False),
        sa.Column("secret_ciphertext", sa.Text(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("pending_expires_at", TZ),
        sa.Column("activated_at", TZ),
        sa.Column("last_used_step", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("user_id", "status", name="uq_user_mfa_user_id"),
        sa.CheckConstraint("status IN ('pending', 'active')", name="ck_user_mfa_status"),
    )
    op.create_index("ix_user_mfa_user_id", "user_mfa", ["user_id"])

    op.create_table(
        "mfa_recovery_codes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code_hash", sa.Text(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("used_at", TZ),
    )
    op.create_index("ix_mfa_recovery_codes_user_id", "mfa_recovery_codes", ["user_id"])

    op.create_table(
        "auth_challenges",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("purpose", sa.String(10), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consumed_at", TZ),
        sa.Column("ip", sa.String(64)),
        sa.CheckConstraint("purpose IN ('totp', 'enroll')", name="ck_auth_challenges_purpose"),
    )
    op.create_index("ix_auth_challenges_user_id", "auth_challenges", ["user_id"])
    op.create_index("ix_auth_challenges_expires_at", "auth_challenges", ["expires_at"])

    op.create_table(
        "security_policies",
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("role", sa.String(20), primary_key=True),
        sa.Column("require_mfa", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("enforce_from", TZ),
        sa.Column("updated_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "security_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE")),
        sa.Column("at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("event", sa.String(60), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("ip", sa.String(64)),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("notify", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("seen_at", TZ),
    )
    op.create_index("ix_security_events_org_at", "security_events", ["organization_id", "at"])
    op.create_index("ix_security_events_subject_at", "security_events", ["subject_id", "at"])

    op.create_table(
        "store_write_authorizations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("sessions.id", ondelete="SET NULL")),
        sa.Column("purpose", sa.String(40), nullable=False),
        sa.Column("scope", sa.String(200), nullable=False),
        sa.Column("items_sha256", sa.String(64), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mfa", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("revoked_at", TZ),
        sa.Column("revoked_reason", sa.String(120)),
    )
    op.create_index("ix_store_write_authorizations_user", "store_write_authorizations", ["user_id", "revoked_at"])


def downgrade():
    for table in ("store_write_authorizations", "security_events", "security_policies", "auth_challenges",
                  "mfa_recovery_codes", "user_mfa"):
        op.drop_table(table)
    op.drop_column("login_attempts", "stage")
    for name in ("revoked_reason", "reauth_mfa", "reauth_at", "mfa_verified", "user_agent", "ip", "last_seen_at"):
        op.drop_column("sessions", name)
