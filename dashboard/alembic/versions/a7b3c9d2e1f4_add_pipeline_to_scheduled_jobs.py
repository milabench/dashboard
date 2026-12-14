"""Add pipeline to scheduled_jobs: a schedule can start a saved bujang pipeline

Revision ID: a7b3c9d2e1f4
Revises: 34c5ac652f11
Create Date: 2026-12-11 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7b3c9d2e1f4'
down_revision: Union[str, None] = '34c5ac652f11'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'scheduled_jobs',
        sa.Column('pipeline', sa.String(length=256), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('scheduled_jobs', 'pipeline')
