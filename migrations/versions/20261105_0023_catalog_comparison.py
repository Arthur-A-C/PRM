"""Comparação de catálogos próprios × concorrentes (Eco, Dimensional): importação versionada, pares, cobertura e revisão.

Aditiva: dez tabelas novas com prefixo ``cmp_``; nenhuma tabela existente é alterada. O downgrade remove apenas estas
tabelas (com os dados da comparação); catálogos publicados, Radar e demais módulos não são tocados.

Revision ID: 20261105_0023
Revises: 20261104_0022
"""
from alembic import op
import sqlalchemy as sa

revision = "20261105_0023"
down_revision = "20261104_0022"
branch_labels = None
depends_on = None

TABLES = ("cmp_issues", "cmp_reviews", "cmp_coverage", "cmp_pairs", "cmp_runs", "cmp_offers", "cmp_observations", "cmp_variants",
          "cmp_rejections", "cmp_imports", "cmp_sources")


def upgrade():
    op.create_table('cmp_sources',
        sa.Column('organization_id', sa.Uuid(), sa.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('code', sa.String(40), nullable=False),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('kind', sa.String(10), nullable=False),
        sa.Column('adapter', sa.String(60), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('organization_id', 'code', name='uq_cmp_source_org_code'),
        sa.CheckConstraint("kind IN ('own','external')", name='cmp_source_kind_allowed'),
    )
    op.create_index('ix_cmp_sources_organization_id', 'cmp_sources', ['organization_id'])
    op.create_table('cmp_imports',
        sa.Column('organization_id', sa.Uuid(), sa.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('source_id', sa.Uuid(), sa.ForeignKey('cmp_sources.id', ondelete='CASCADE'), nullable=False),
        sa.Column('file_name', sa.String(300), nullable=False),
        sa.Column('file_sha256', sa.String(64), nullable=False),
        sa.Column('rule_version', sa.String(80), nullable=False),
        sa.Column('content_key', sa.String(64), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('counts', sa.JSON(), nullable=False),
        sa.Column('diagnostics', sa.JSON(), nullable=False),
        sa.Column('imported_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('activated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('organization_id', 'source_id', 'content_key', name='uq_cmp_import_content'),
        sa.CheckConstraint("status IN ('staging','active','superseded','failed')", name='cmp_import_status_allowed'),
    )
    op.create_index('ix_cmp_imports_source_id', 'cmp_imports', ['source_id'])
    op.create_index('ix_cmp_imports_organization_id', 'cmp_imports', ['organization_id'])
    op.create_index('ix_cmp_imports_status', 'cmp_imports', ['status'])
    op.create_table('cmp_rejections',
        sa.Column('import_id', sa.Uuid(), sa.ForeignKey('cmp_imports.id', ondelete='CASCADE'), nullable=False),
        sa.Column('logical_line', sa.Integer(), nullable=True),
        sa.Column('reason', sa.String(300), nullable=False),
        sa.Column('raw', sa.JSON(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
    )
    op.create_index('ix_cmp_rejections_import_id', 'cmp_rejections', ['import_id'])
    op.create_table('cmp_variants',
        sa.Column('organization_id', sa.Uuid(), sa.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('import_id', sa.Uuid(), sa.ForeignKey('cmp_imports.id', ondelete='CASCADE'), nullable=False),
        sa.Column('source_code', sa.String(40), nullable=False),
        sa.Column('local_key', sa.String(120), nullable=False),
        sa.Column('logical_line', sa.Integer(), nullable=True),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('brand', sa.String(200), nullable=False),
        sa.Column('manufacturer', sa.String(200), nullable=False),
        sa.Column('manufacturer_status', sa.String(40), nullable=False),
        sa.Column('model_candidates', sa.JSON(), nullable=False),
        sa.Column('ean', sa.String(40), nullable=False),
        sa.Column('ean_status', sa.String(30), nullable=False),
        sa.Column('family', sa.String(80), nullable=False),
        sa.Column('subtype', sa.String(80), nullable=False),
        sa.Column('role', sa.String(40), nullable=False),
        sa.Column('domain', sa.String(60), nullable=False),
        sa.Column('classification_rule', sa.String(300), nullable=False),
        sa.Column('category', sa.Text(), nullable=False),
        sa.Column('url', sa.Text(), nullable=False),
        sa.Column('flags', sa.JSON(), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('raw', sa.JSON(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.UniqueConstraint('import_id', 'local_key', name='uq_cmp_variant_import_key'),
    )
    op.create_index('ix_cmp_variants_source_code', 'cmp_variants', ['source_code'])
    op.create_index('ix_cmp_variants_family', 'cmp_variants', ['family'])
    op.create_index('ix_cmp_variants_import_id', 'cmp_variants', ['import_id'])
    op.create_index('ix_cmp_variant_org_key', 'cmp_variants', ['organization_id', 'local_key'])
    op.create_index('ix_cmp_variants_organization_id', 'cmp_variants', ['organization_id'])
    op.create_index('ix_cmp_variant_org_family', 'cmp_variants', ['organization_id', 'family'])
    op.create_table('cmp_observations',
        sa.Column('variant_id', sa.Uuid(), sa.ForeignKey('cmp_variants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('import_id', sa.Uuid(), sa.ForeignKey('cmp_imports.id', ondelete='CASCADE'), nullable=False),
        sa.Column('attribute', sa.String(120), nullable=False),
        sa.Column('raw_name', sa.String(300), nullable=False),
        sa.Column('raw_value', sa.Text(), nullable=False),
        sa.Column('normalized', sa.Text(), nullable=False),
        sa.Column('unit', sa.String(40), nullable=False),
        sa.Column('scope', sa.String(80), nullable=False),
        sa.Column('state', sa.String(40), nullable=False),
        sa.Column('rule', sa.String(120), nullable=False),
        sa.Column('evidence', sa.JSON(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
    )
    op.create_index('ix_cmp_observations_import_id', 'cmp_observations', ['import_id'])
    op.create_index('ix_cmp_observation_variant', 'cmp_observations', ['variant_id'])
    op.create_table('cmp_offers',
        sa.Column('variant_id', sa.Uuid(), sa.ForeignKey('cmp_variants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('import_id', sa.Uuid(), sa.ForeignKey('cmp_imports.id', ondelete='CASCADE'), nullable=False),
        sa.Column('condition', sa.String(40), nullable=False),
        sa.Column('price', sa.Numeric(14, 2), nullable=True),
        sa.Column('price_raw', sa.String(60), nullable=False),
        sa.Column('price_status', sa.String(40), nullable=False),
        sa.Column('currency', sa.String(10), nullable=False),
        sa.Column('availability', sa.String(40), nullable=False),
        sa.Column('availability_raw', sa.String(200), nullable=False),
        sa.Column('stock_raw', sa.String(60), nullable=False),
        sa.Column('stock_reliable', sa.Boolean(), nullable=False),
        sa.Column('observed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sale_unit', sa.String(60), nullable=False),
        sa.Column('hidden', sa.Boolean(), nullable=False),
        sa.Column('blocks', sa.JSON(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
    )
    op.create_index('ix_cmp_offers_import_id', 'cmp_offers', ['import_id'])
    op.create_index('ix_cmp_offers_variant_id', 'cmp_offers', ['variant_id'])
    op.create_table('cmp_runs',
        sa.Column('organization_id', sa.Uuid(), sa.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('rule_version', sa.String(120), nullable=False),
        sa.Column('imports', sa.JSON(), nullable=False),
        sa.Column('counts', sa.JSON(), nullable=False),
        sa.Column('profiles', sa.JSON(), nullable=False),
        sa.Column('report_path', sa.Text(), nullable=False),
        sa.Column('duration_seconds', sa.Numeric(10, 2), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error', sa.Text(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('running','completed','failed')", name='cmp_run_status_allowed'),
    )
    op.create_index('ix_cmp_runs_organization_id', 'cmp_runs', ['organization_id'])
    op.create_table('cmp_pairs',
        sa.Column('run_id', sa.Uuid(), sa.ForeignKey('cmp_runs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('external_variant_id', sa.Uuid(), sa.ForeignKey('cmp_variants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('own_variant_id', sa.Uuid(), sa.ForeignKey('cmp_variants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('external_key', sa.String(120), nullable=False),
        sa.Column('own_key', sa.String(120), nullable=False),
        sa.Column('external_source', sa.String(40), nullable=False),
        sa.Column('own_source', sa.String(40), nullable=False),
        sa.Column('family', sa.String(80), nullable=False),
        sa.Column('retrieval', sa.JSON(), nullable=False),
        sa.Column('decision', sa.String(40), nullable=False),
        sa.Column('decision_source', sa.String(20), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('requirements', sa.JSON(), nullable=False),
        sa.Column('identity', sa.JSON(), nullable=False),
        sa.Column('price', sa.JSON(), nullable=False),
        sa.Column('rank', sa.Integer(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.UniqueConstraint('run_id', 'external_variant_id', 'own_variant_id', name='uq_cmp_pair_run'),
    )
    op.create_index('ix_cmp_pairs_run_id', 'cmp_pairs', ['run_id'])
    op.create_index('ix_cmp_pair_run_decision', 'cmp_pairs', ['run_id', 'decision'])
    op.create_index('ix_cmp_pairs_external_variant_id', 'cmp_pairs', ['external_variant_id'])
    op.create_index('ix_cmp_pair_run_own', 'cmp_pairs', ['run_id', 'own_variant_id'])
    op.create_table('cmp_coverage',
        sa.Column('run_id', sa.Uuid(), sa.ForeignKey('cmp_runs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('variant_id', sa.Uuid(), sa.ForeignKey('cmp_variants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('direction', sa.String(10), nullable=False),
        sa.Column('source_code', sa.String(40), nullable=False),
        sa.Column('local_key', sa.String(120), nullable=False),
        sa.Column('family', sa.String(80), nullable=False),
        sa.Column('state', sa.String(40), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('by_counterpart', sa.JSON(), nullable=False),
        sa.Column('pairs', sa.Integer(), nullable=False),
        sa.Column('indicators', sa.JSON(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.UniqueConstraint('run_id', 'variant_id', name='uq_cmp_coverage_run_variant'),
    )
    op.create_index('ix_cmp_coverage_run_dir_state', 'cmp_coverage', ['run_id', 'direction', 'state'])
    op.create_index('ix_cmp_coverage_run_id', 'cmp_coverage', ['run_id'])
    op.create_index('ix_cmp_coverage_run_family', 'cmp_coverage', ['run_id', 'family'])
    op.create_table('cmp_reviews',
        sa.Column('organization_id', sa.Uuid(), sa.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('external_key', sa.String(120), nullable=False),
        sa.Column('own_key', sa.String(120), nullable=False),
        sa.Column('decision', sa.String(30), nullable=False),
        sa.Column('justification', sa.Text(), nullable=False),
        sa.Column('author_id', sa.Uuid(), sa.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('run_id', sa.Uuid(), sa.ForeignKey('cmp_runs.id', ondelete='SET NULL'), nullable=True),
        sa.Column('pair_snapshot', sa.JSON(), nullable=False),
        sa.Column('superseded', sa.Boolean(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("decision IN ('mesmo_item','alternativa_validada','rejeitado')", name='cmp_review_decision_allowed'),
    )
    op.create_index('ix_cmp_review_pair', 'cmp_reviews', ['organization_id', 'external_key', 'own_key'])
    op.create_index('ix_cmp_reviews_organization_id', 'cmp_reviews', ['organization_id'])

    op.create_table('cmp_issues',
        sa.Column('run_id', sa.Uuid(), sa.ForeignKey('cmp_runs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('variant_id', sa.Uuid(), sa.ForeignKey('cmp_variants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('local_key', sa.String(120), nullable=False),
        sa.Column('side', sa.String(10), nullable=False),
        sa.Column('source_code', sa.String(40), nullable=False),
        sa.Column('family', sa.String(80), nullable=False),
        sa.Column('code', sa.String(120), nullable=False),
        sa.Column('category', sa.String(30), nullable=False),
        sa.Column('severity', sa.String(20), nullable=False),
        sa.Column('label', sa.String(300), nullable=False),
        sa.Column('detail', sa.Text(), nullable=False),
        sa.Column('action', sa.Text(), nullable=False),
        sa.Column('evidence', sa.JSON(), nullable=False),
        sa.Column('id', sa.Uuid(), primary_key=True, nullable=False),
    )
    op.create_index('ix_cmp_issues_run_id', 'cmp_issues', ['run_id'])
    op.create_index('ix_cmp_issues_variant_id', 'cmp_issues', ['variant_id'])
    op.create_index('ix_cmp_issue_run_code', 'cmp_issues', ['run_id', 'code'])
    op.create_index('ix_cmp_issue_run_source', 'cmp_issues', ['run_id', 'source_code', 'severity'])


def downgrade():
    for table in TABLES:
        op.drop_table(table)
