"""Radar 2.0: classe de equivalência técnica do produto encontrado (seção "Produtos equivalentes encontrados").

Aditiva: uma coluna anulável e um índice (sem reescrita de linhas). Os valores são preenchidos na próxima comparação
(pesquisa ou "Atualizar perfil", que recompara sem acessar a rede). O downgrade remove só o que esta revisão criou.

Revision ID: 20261104_0022
Revises: 20261104_0021
"""
from alembic import op
import sqlalchemy as sa

revision = "20261104_0022"
down_revision = "20261104_0021"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("radar_products") as table:
        table.add_column(sa.Column("equivalence_level", sa.String(30), nullable=True))
    op.create_index("ix_radar_product_org_equivalence", "radar_products", ["organization_id", "equivalence_level"])


def downgrade():
    op.drop_index("ix_radar_product_org_equivalence", table_name="radar_products")
    with op.batch_alter_table("radar_products") as table:
        table.drop_column("equivalence_level")
