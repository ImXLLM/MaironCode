"""partial indexes for invoice worker queues

Revision ID: ca306931b9f1
Revises: 7f0be54531f2
Create Date: 2026-12-26 22:09:42.425069

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'ca306931b9f1'
down_revision: Union[str, Sequence[str], None] = '7f0be54531f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _index_exists(name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(idx["name"] == name for idx in insp.get_indexes("invoices"))


def upgrade() -> None:
    """دو ایندکس جزئی برای صف‌های داغ worker.

    ایدمپوتنت است: دیتابیس production قدیمی (بدون این ایندکس‌ها، بعد از stamp روی
    revision اولیه) ایندکس‌ها را می‌گیرد؛ دیتابیسی که با کد جدید via create_all
    ساخته شده از قبل دارد و رد می‌شود. فقط در حالت online اجرا شود.
    """
    if not _index_exists("ix_invoices_pending_expiry"):
        op.create_index(
            "ix_invoices_pending_expiry", "invoices", ["expires_at"], unique=False,
            postgresql_where=sa.text("status = 'PENDING'"),
            sqlite_where=sa.text("status = 'PENDING'"),
        )
    if not _index_exists("ix_invoices_undelivered"):
        op.create_index(
            "ix_invoices_undelivered", "invoices", ["status", "id"], unique=False,
            postgresql_where=sa.text("status = 'PAID' AND delivered_at IS NULL"),
            sqlite_where=sa.text("status = 'PAID' AND delivered_at IS NULL"),
        )


def downgrade() -> None:
    """Downgrade schema."""
    if _index_exists("ix_invoices_undelivered"):
        op.drop_index("ix_invoices_undelivered", table_name="invoices")
    if _index_exists("ix_invoices_pending_expiry"):
        op.drop_index("ix_invoices_pending_expiry", table_name="invoices")
