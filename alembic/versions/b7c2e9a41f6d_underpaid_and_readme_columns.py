"""underpaid expiry + product readme columns

Revision ID: b7c2e9a41f6d
Revises: a9c4d7e21b5f
Create Date: 2026-12-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7c2e9a41f6d'
down_revision: Union[str, Sequence[str], None] = 'a9c4d7e21b5f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('invoices', sa.Column('underpaid_expires_at', sa.BigInteger(), nullable=True))
    op.add_column('products', sa.Column('readme_content', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('products', 'readme_content')
    op.drop_column('invoices', 'underpaid_expires_at')
