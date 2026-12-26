"""فاز ۱ دیتابیس: pool شرطی PostgreSQL، ایندکس‌های جزئی worker، و aggregation گزارش فروش."""
import time

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex

import database
from database import Product
from handlers import sales as sales_mod
from payments.models import Invoice


# ---------------- pool ----------------

def test_engine_kwargs_postgres_defaults(monkeypatch):
    for k in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT", "DB_POOL_RECYCLE"):
        monkeypatch.delenv(k, raising=False)
    kw = database._engine_kwargs("postgresql+asyncpg://u:p@h/db")
    assert kw == {
        "pool_size": 5,
        "max_overflow": 5,
        "pool_timeout": 30,
        "pool_recycle": 1800,
        "pool_pre_ping": True,
    }


def test_engine_kwargs_postgres_env_override(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "9")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "2")
    kw = database._engine_kwargs("postgresql+asyncpg://u:p@h/db")
    assert kw["pool_size"] == 9 and kw["max_overflow"] == 2


def test_engine_kwargs_sqlite_is_empty():
    # aiosqlite گزینه‌های pool را نمی‌شناسد؛ نباید پاس داده شوند.
    assert database._engine_kwargs("sqlite+aiosqlite:///shop.db") == {}


# ---------------- partial indexes ----------------

def test_invoice_partial_indexes_registered():
    by_name = {idx.name: idx for idx in Invoice.__table_args__}  # type: ignore[attr-defined]
    assert "ix_invoices_pending_expiry" in by_name
    assert "ix_invoices_undelivered" in by_name
    for idx in by_name.values():
        assert idx.dialect_options["postgresql"]["where"] is not None
        assert idx.dialect_options["sqlite"]["where"] is not None


def test_partial_index_ddl_compiles_on_both_dialects():
    for idx in Invoice.__table_args__:  # type: ignore[attr-defined]
        ddl_pg = str(CreateIndex(idx).compile(dialect=postgresql.dialect()))
        ddl_lite = str(CreateIndex(idx).compile(dialect=sqlite.dialect()))
        assert "WHERE" in ddl_pg.upper()
        assert "WHERE" in ddl_lite.upper()


# ---------------- sales aggregation (COALESCE paid_at/created_at) ----------------

@pytest.fixture
async def sales_env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'phase1.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


async def test_sales_report_sql_aggregation_with_legacy_paid_at_fallback(sales_env):
    now = int(time.time())
    async with sales_env() as s:
        prod = Product(name="p1", price=2.0, product_type="digital", active=True)
        s.add(prod)
        await s.flush()
        # فاکتور قدیمی: paid_at ندارد -> زمان ساخت ملاک است (داخل پنجره ۲۴ساعته)
        s.add(Invoice(user_id=1, product_id=prod.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=2_000_000,
                      status="PAID", created_at=now - 3600, expires_at=now + 3600,
                      paid_at=None))
        # paid_at ده روز پیش -> در پنجره ۲۴ساعته و ۷روزه نیست، ولی در «همه‌ی زمان» هست
        s.add(Invoice(user_id=1, product_id=prod.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=3_000_000,
                      status="PAID", created_at=now - 3600, expires_at=now + 3600,
                      paid_at=now - 10 * 86_400))
        await s.commit()

    text = await sales_mod.build_sales_report(now=now)
    assert "همه‌ی زمان: 2 فروش" in text
    assert "۲۴ ساعت گذشته: 1 فروش" in text
    assert "p1: 2 فروش" in text

    async with sales_env() as s:
        n = (await s.execute(select(func.count(Invoice.id)))).scalar_one()
        assert n == 2
