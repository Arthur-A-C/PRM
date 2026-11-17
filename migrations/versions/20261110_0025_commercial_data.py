"""Evolução comercial: execuções de importação de fornecedores (CSV) e pedidos da Central de Exportações.

Somente cria duas tabelas novas; nenhuma tabela existente é alterada. A etapa "Em análise" do Kanban não precisa de
migration (suppliers.stage é texto livre validado na aplicação).

Revision ID: 20261110_0025
Revises: 20261106_0024
"""
from alembic import op
import sqlalchemy as sa

revision = "20261110_0025"
down_revision = "20261106_0024"
branch_labels = None
depends_on = None


def _base():
    return [sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def _json(name):
    return sa.Column(name, sa.JSON(), nullable=False, server_default=sa.text("'{}'::json"))


def upgrade():
    op.create_table("supplier_import_runs", *_base(),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("file_name", sa.String(200), nullable=False), sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="previewed"),
        sa.Column("rows_total", sa.Integer(), nullable=False, server_default="0"),
        _json("detection"), _json("data"), _json("mapping"), _json("report"),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('previewed','completed','failed')", name="ck_supplier_import_runs_supplier_import_status_allowed"))
    op.create_index("ix_supplier_import_runs_organization_id", "supplier_import_runs", ["organization_id"])
    op.create_index("ix_supplier_import_runs_actor_id", "supplier_import_runs", ["actor_id"])
    op.create_index("ix_supplier_import_org_sha", "supplier_import_runs", ["organization_id", "file_sha256"])

    op.create_table("data_export_jobs", *_base(),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("format", sa.String(10), nullable=False),
        _json("request"), _json("progress"),
        sa.Column("file_name", sa.String(200), nullable=False, server_default=""),
        sa.Column("file_size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        _json("audit"),
        sa.Column("started_at", sa.DateTime(timezone=True)), sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('queued','running','completed','failed','expired')", name="ck_data_export_jobs_data_export_status_allowed"),
        sa.CheckConstraint("format IN ('csv','xlsx','zip')", name="ck_data_export_jobs_data_export_format_allowed"))
    op.create_index("ix_data_export_jobs_organization_id", "data_export_jobs", ["organization_id"])
    op.create_index("ix_data_export_jobs_actor_id", "data_export_jobs", ["actor_id"])
    op.create_index("ix_data_export_jobs_status", "data_export_jobs", ["status"])
    op.create_index("ix_data_export_jobs_expires_at", "data_export_jobs", ["expires_at"])
    op.create_index("ix_data_export_org_actor_created", "data_export_jobs", ["organization_id", "actor_id", "created_at"])


def downgrade():
    op.drop_table("data_export_jobs")
    op.drop_table("supplier_import_runs")
