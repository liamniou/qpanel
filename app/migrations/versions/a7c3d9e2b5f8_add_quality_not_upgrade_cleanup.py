"""Add queue cleanup option for lower-quality downloads

Revision ID: a7c3d9e2b5f8
Revises: d5a8e3f1c7b2
Create Date: 2026-12-24 11:35:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a7c3d9e2b5f8'
down_revision = 'd5a8e3f1c7b2'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if 'arr_instance' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('arr_instance')]
        if 'remove_category_on_quality_not_upgrade' not in existing_columns:
            with op.batch_alter_table('arr_instance', schema=None) as batch_op:
                batch_op.add_column(sa.Column('remove_category_on_quality_not_upgrade', sa.Boolean(), nullable=True))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if 'arr_instance' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('arr_instance')]
        if 'remove_category_on_quality_not_upgrade' in existing_columns:
            with op.batch_alter_table('arr_instance', schema=None) as batch_op:
                batch_op.drop_column('remove_category_on_quality_not_upgrade')
