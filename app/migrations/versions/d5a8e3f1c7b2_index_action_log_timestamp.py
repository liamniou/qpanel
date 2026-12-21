"""Index action_log.timestamp: logs are listed newest first

Revision ID: d5a8e3f1c7b2
Revises: c4e9a2f7b1d8
Create Date: 2026-12-21 14:45:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd5a8e3f1c7b2'
down_revision = 'c4e9a2f7b1d8'
branch_labels = None
depends_on = None

INDEX = 'ix_action_log_timestamp'


def _indexes():
    inspector = sa.inspect(op.get_bind())
    if 'action_log' not in inspector.get_table_names():
        return None
    return {index['name'] for index in inspector.get_indexes('action_log')}


def upgrade():
    indexes = _indexes()
    if indexes is not None and INDEX not in indexes:
        op.create_index(INDEX, 'action_log', ['timestamp'])


def downgrade():
    indexes = _indexes()
    if indexes is not None and INDEX in indexes:
        op.drop_index(INDEX, table_name='action_log')
