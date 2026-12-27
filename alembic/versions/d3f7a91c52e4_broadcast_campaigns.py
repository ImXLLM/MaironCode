"""broadcast campaigns: campaigns, deliveries, marketing opt-outs

Revision ID: d3f7a91c52e4
Revises: c9d4a7e83b21
Create Date: 2026-12-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd3f7a91c52e4'
down_revision: Union[str, Sequence[str], None] = 'c9d4a7e83b21'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('broadcast_campaigns',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('kind', sa.String(length=20), server_default='broadcast', nullable=False),
    sa.Column('audience', sa.String(length=20), server_default='buyers', nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), server_default='QUEUED', nullable=False),
    sa.Column('total_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('sent_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('blocked_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('failed_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('skipped_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_by', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('started_at', sa.BigInteger(), nullable=True),
    sa.Column('finished_at', sa.BigInteger(), nullable=True),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_broadcast_campaigns_status', 'broadcast_campaigns', ['status'], unique=False)
    op.create_index('ix_broadcast_campaigns_product_id', 'broadcast_campaigns', ['product_id'], unique=False)

    op.create_table('broadcast_deliveries',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('status', sa.String(length=20), server_default='PENDING', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('last_error', sa.String(length=300), nullable=True),
    sa.Column('sent_at', sa.BigInteger(), nullable=True),
    sa.ForeignKeyConstraint(['campaign_id'], ['broadcast_campaigns.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('campaign_id', 'user_id', name='uq_broadcast_delivery_user')
    )
    op.create_index('ix_broadcast_deliveries_campaign_id', 'broadcast_deliveries', ['campaign_id'], unique=False)
    op.create_index('ix_broadcast_deliveries_user_id', 'broadcast_deliveries', ['user_id'], unique=False)
    op.create_index('ix_broadcast_deliveries_status', 'broadcast_deliveries', ['status'], unique=False)

    op.create_table('marketing_optouts',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.PrimaryKeyConstraint('user_id')
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('marketing_optouts')
    op.drop_index('ix_broadcast_deliveries_status', table_name='broadcast_deliveries')
    op.drop_index('ix_broadcast_deliveries_user_id', table_name='broadcast_deliveries')
    op.drop_index('ix_broadcast_deliveries_campaign_id', table_name='broadcast_deliveries')
    op.drop_table('broadcast_deliveries')
    op.drop_index('ix_broadcast_campaigns_product_id', table_name='broadcast_campaigns')
    op.drop_index('ix_broadcast_campaigns_status', table_name='broadcast_campaigns')
    op.drop_table('broadcast_campaigns')
