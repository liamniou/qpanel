"""Remember where a Sonarr upgrade check stopped part-way through a series

Revision ID: c4e9a2f7b1d8
Revises: b8d3e6f1a4c9
Create Date: 2026-12-21 00:10:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c4e9a2f7b1d8'
down_revision = 'b8d3e6f1a4c9'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if 'arr_instance' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('arr_instance')]
        if 'upgrade_resume' not in existing_columns:
            with op.batch_alter_table('arr_instance', schema=None) as batch_op:
                batch_op.add_column(sa.Column('upgrade_resume', sa.Text(), nullable=True))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if 'arr_instance' in inspector.get_table_names():
        existing_columns = [col['name'] for col in inspector.get_columns('arr_instance')]
        if 'upgrade_resume' in existing_columns:
            with op.batch_alter_table('arr_instance', schema=None) as batch_op:
                batch_op.drop_column('upgrade_resume')
