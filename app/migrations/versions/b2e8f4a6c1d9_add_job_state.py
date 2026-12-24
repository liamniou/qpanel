"""Add when each scheduler job last ran, and its result

Revision ID: b2e8f4a6c1d9
Revises: a7c3d9e2b5f8
Create Date: 2026-12-24 12:20:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b2e8f4a6c1d9'
down_revision = 'a7c3d9e2b5f8'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if 'job_state' not in inspector.get_table_names():
        op.create_table(
            'job_state',
            sa.Column('job', sa.String(length=50), primary_key=True),
            sa.Column('last_run', sa.DateTime(), nullable=True),
            sa.Column('last_result', sa.Text(), nullable=True),
        )


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if 'job_state' in inspector.get_table_names():
        op.drop_table('job_state')
