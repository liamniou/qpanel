"""Add per-tracker seed times and the rule flag that uses them

Revision ID: a3f9c1e7b5d2
Revises: f4d2b8c6a1e7
Create Date: 2026-12-20 17:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a3f9c1e7b5d2'
down_revision = 'f4d2b8c6a1e7'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if 'tracker_seed_time' not in inspector.get_table_names():
        op.create_table(
            'tracker_seed_time',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('tracker', sa.String(length=255), nullable=False, unique=True),
            sa.Column('seed_time', sa.Integer(), nullable=False),
        )
    if 'rule' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('rule')]
        if 'use_tracker_seed_time' not in existing_columns:
            with op.batch_alter_table('rule', schema=None) as batch_op:
                batch_op.add_column(sa.Column('use_tracker_seed_time', sa.Boolean(), nullable=True))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if 'rule' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('rule')]
        if 'use_tracker_seed_time' in existing_columns:
            with op.batch_alter_table('rule', schema=None) as batch_op:
                batch_op.drop_column('use_tracker_seed_time')
    if 'tracker_seed_time' in inspector.get_table_names():
        op.drop_table('tracker_seed_time')
