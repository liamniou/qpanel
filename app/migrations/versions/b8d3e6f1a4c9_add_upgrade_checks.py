"""Add Upgradinatorr-style upgrade checks for arr instances

Revision ID: b8d3e6f1a4c9
Revises: a3f9c1e7b5d2
Create Date: 2026-12-20 23:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b8d3e6f1a4c9'
down_revision = 'a3f9c1e7b5d2'
branch_labels = None
depends_on = None

ARR_COLUMNS = (
    ('upgrade_enabled', sa.Boolean()),
    ('upgrade_count', sa.Integer()),
    ('upgrade_interval_hours', sa.Integer()),
    ('upgrade_tag', sa.String(length=100)),
    ('upgrade_ignore_tag', sa.String(length=100)),
    ('upgrade_status', sa.String(length=20)),
    ('upgrade_quality_profile_id', sa.Integer()),
    ('upgrade_restart_rounds', sa.Boolean()),
    ('upgrade_last_run', sa.DateTime()),
    ('upgrade_last_result', sa.Text()),
)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if 'arr_instance' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('arr_instance')]
        with op.batch_alter_table('arr_instance', schema=None) as batch_op:
            for name, column_type in ARR_COLUMNS:
                if name not in existing_columns:
                    batch_op.add_column(sa.Column(name, column_type, nullable=True))
    if 'upgrade_candidate' not in inspector.get_table_names():
        op.create_table(
            'upgrade_candidate',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('arr_instance_id', sa.Integer(), sa.ForeignKey('arr_instance.id'), nullable=False),
            sa.Column('item_id', sa.Integer(), nullable=False),
            sa.Column('season_number', sa.Integer(), nullable=True),
            sa.Column('title', sa.String(length=500), nullable=False),
            sa.Column('title_slug', sa.String(length=500), nullable=True),
            sa.Column('current_key', sa.String(length=100), nullable=True),
            sa.Column('current_files', sa.Integer(), nullable=True),
            sa.Column('current_quality', sa.String(length=100), nullable=True),
            sa.Column('current_score', sa.Integer(), nullable=True),
            sa.Column('current_size', sa.BigInteger(), nullable=True),
            sa.Column('release_title', sa.String(length=500), nullable=False),
            sa.Column('release_guid', sa.Text(), nullable=False),
            sa.Column('release_indexer_id', sa.Integer(), nullable=False),
            sa.Column('release_indexer', sa.String(length=200), nullable=True),
            sa.Column('release_quality', sa.String(length=100), nullable=True),
            sa.Column('release_score', sa.Integer(), nullable=True),
            sa.Column('release_size', sa.BigInteger(), nullable=True),
            sa.Column('release_seeders', sa.Integer(), nullable=True),
            sa.Column('release_published', sa.DateTime(), nullable=True),
            sa.Column('release_info_url', sa.Text(), nullable=True),
            sa.Column('release_episodes', sa.String(length=100), nullable=True),
            sa.Column('other_approved', sa.Integer(), nullable=True),
            sa.Column('found_at', sa.DateTime(), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False),
            sa.Column('status_at', sa.DateTime(), nullable=True),
        )


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if 'upgrade_candidate' in inspector.get_table_names():
        op.drop_table('upgrade_candidate')
    if 'arr_instance' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('arr_instance')]
        with op.batch_alter_table('arr_instance', schema=None) as batch_op:
            for name, _ in ARR_COLUMNS:
                if name in existing_columns:
                    batch_op.drop_column(name)
