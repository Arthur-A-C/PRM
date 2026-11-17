"""Central de notificações: avisos de tarefas de fornecedor e índice da caixa de entrada.

Reaproveita `activity_alerts` (destinatário, tipo, `read_at`, `resolved`): o alvo passa a ser uma atividade OU uma
tarefa de fornecedor. Aditiva: o código anterior continua lendo só os avisos de atividade (join interno).

Idempotente: a 0009 cria `activity_alerts` a partir do modelo atual, então numa instalação nova a coluna, a checagem e
os índices já existem; aqui só se cria o que falta (a FK para `supplier_tasks` é sempre criada aqui).
"""
from alembic import op
import sqlalchemy as sa

revision = '20261028_0019'
down_revision = '20261027_0018'
branch_labels = depends_on = None

TABLE = 'activity_alerts'
FK = 'fk_activity_alerts_supplier_task_id_supplier_tasks'
CHECK = 'ck_activity_alerts_alert_target'


def state():
    inspector = sa.inspect(op.get_bind())
    return ({c['name']: c for c in inspector.get_columns(TABLE)}, {i['name'] for i in inspector.get_indexes(TABLE)},
            {f['name'] for f in inspector.get_foreign_keys(TABLE)}, {c['name'] for c in inspector.get_check_constraints(TABLE)})


def upgrade():
    columns, indexes, fks, checks = state()
    with op.batch_alter_table(TABLE) as table:
        if not columns['activity_id']['nullable']:
            table.alter_column('activity_id', existing_type=sa.Uuid(), nullable=True)
        if 'supplier_task_id' not in columns:
            table.add_column(sa.Column('supplier_task_id', sa.Uuid(), nullable=True))
        if FK not in fks:
            table.create_foreign_key(FK, 'supplier_tasks', ['supplier_task_id'], ['id'], ondelete='CASCADE')
        if CHECK not in checks:
            table.create_check_constraint(op.f(CHECK), 'activity_id IS NOT NULL OR supplier_task_id IS NOT NULL')
    if 'ix_activity_alerts_supplier_task_id' not in indexes:
        op.create_index('ix_activity_alerts_supplier_task_id', TABLE, ['supplier_task_id'])
    if 'uq_activity_alert_task_identity' not in indexes:
        op.create_index('uq_activity_alert_task_identity', TABLE, ['supplier_task_id', 'kind', 'recipient_id'], unique=True,
                        postgresql_where=sa.text('supplier_task_id IS NOT NULL'), sqlite_where=sa.text('supplier_task_id IS NOT NULL'))
    if 'ix_activity_alert_inbox' not in indexes:
        op.create_index('ix_activity_alert_inbox', TABLE, ['recipient_id', 'resolved', 'created_at'])


def downgrade():
    op.execute(sa.text(f"DELETE FROM {TABLE} WHERE activity_id IS NULL"))
    op.drop_index('ix_activity_alert_inbox', table_name=TABLE)
    op.drop_index('uq_activity_alert_task_identity', table_name=TABLE)
    op.drop_index('ix_activity_alerts_supplier_task_id', table_name=TABLE)
    with op.batch_alter_table(TABLE) as table:
        table.drop_constraint(op.f(CHECK), type_='check')
        table.drop_constraint(FK, type_='foreignkey')
        table.drop_column('supplier_task_id')
        table.alter_column('activity_id', existing_type=sa.Uuid(), nullable=False)
