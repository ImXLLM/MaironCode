"""big update: category sort/icon/active, coupon tables, relations, reviews

Revision ID: c9d4a7e83b21
Revises: b7c2e9a41f6d
Create Date: 2026-12-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c9d4a7e83b21'
down_revision: Union[str, Sequence[str], None] = 'b7c2e9a41f6d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('categories', sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False))
    op.add_column('categories', sa.Column('icon', sa.String(length=10), nullable=True))
    op.add_column('categories', sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False))
    op.add_column('invoices', sa.Column('coupon_id', sa.Integer(), nullable=True))
    op.add_column('invoices', sa.Column('discount_micro', sa.BigInteger(), nullable=True))

    op.create_table('product_relations',
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('related_product_id', sa.Integer(), nullable=False),
    sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['related_product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('product_id', 'related_product_id')
    )
    op.create_table('product_reviews',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('comment', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=10), server_default='PENDING', nullable=False),
    sa.Column('is_anonymous', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_product_reviews_product_id', 'product_reviews', ['product_id'], unique=False)
    op.create_index('ix_product_reviews_user_id', 'product_reviews', ['user_id'], unique=False)
    op.create_index('ix_product_reviews_status', 'product_reviews', ['status'], unique=False)

    op.create_table('coupons',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('code', sa.String(length=30), nullable=False),
    sa.Column('discount_type', sa.String(length=10), nullable=False),
    sa.Column('discount_value', sa.BigInteger(), nullable=False),
    sa.Column('max_uses', sa.Integer(), nullable=True),
    sa.Column('used_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('expires_at', sa.BigInteger(), nullable=True),
    sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_coupons_code', 'coupons', ['code'], unique=True)

    op.create_table('coupon_redemptions',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('coupon_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('invoice_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('invoice_id')
    )
    op.create_index('ix_coupon_redemptions_coupon_id', 'coupon_redemptions', ['coupon_id'], unique=False)
    op.create_index('ix_coupon_redemptions_user_id', 'coupon_redemptions', ['user_id'], unique=False)
    op.create_index('ix_invoices_coupon_id', 'invoices', ['coupon_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_invoices_coupon_id', table_name='invoices')
    op.drop_column('invoices', 'discount_micro')
    op.drop_column('invoices', 'coupon_id')
    op.drop_table('coupon_redemptions')
    op.drop_table('coupons')
    op.drop_index('ix_product_reviews_status', table_name='product_reviews')
    op.drop_index('ix_product_reviews_user_id', table_name='product_reviews')
    op.drop_index('ix_product_reviews_product_id', table_name='product_reviews')
    op.drop_table('product_reviews')
    op.drop_table('product_relations')
    op.drop_column('categories', 'is_active')
    op.drop_column('categories', 'icon')
    op.drop_column('categories', 'sort_order')
