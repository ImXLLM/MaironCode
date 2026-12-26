"""تست‌های بخش فروشگاه (UI دکمه‌ای): لیست، جستجو، سبد، ثبت سفارش، سفارش‌ها.

این تست‌ها خاطره‌ی باگ `session.query` را نگه می‌دارند: هر تابعی که
دیتابیس را می‌خواند باید بدون AttributeError اجرا شود.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

import database
import handlers.shop as shop
import seed_demo
from database import Order, OrderItem


@pytest.fixture
async def seeded_db(tmp_path, monkeypatch):
    # دیتابیس موقت جدا برای هر تست
    url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    engine = create_async_engine(url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", session_factory)
    monkeypatch.setattr(seed_demo, "async_session", session_factory)
    monkeypatch.setattr(seed_demo, "init_db", database.init_db)
    await seed_demo.seed()
    shop._carts.clear()
    shop._states.clear()
    yield session_factory
    await engine.dispose()


def _msg(user_id: int = 42, text: str = "") -> MagicMock:
    m = MagicMock()
    m.text = text
    m.from_user.id = user_id
    m.answer = AsyncMock()
    return m


async def test_list_products(seeded_db):
    m = _msg()
    await shop._show_products(m)
    assert "کتاب برنامه" in m.answer.call_args.args[0]


async def test_search_products(seeded_db):
    m = _msg()
    await shop._do_search(m, "لامپ")
    text = m.answer.call_args.args[0]
    assert "لامپ میز کار LED" in text


async def test_search_no_result(seeded_db):
    m = _msg()
    await shop._do_search(m, "ناموجود-xyz")
    assert "یافت نشد" in m.answer.call_args.args[0]


async def test_cart_and_checkout_creates_order(seeded_db):
    uid = 42
    await shop._add_to_cart(_msg(uid), 1)
    await shop._add_to_cart(_msg(uid), 1)  # دو بار → quantity=2
    await shop._checkout(_msg(uid))
    assert shop._get_state(uid) == "address"

    await shop._confirm_order(_msg(uid), "آمستردام، خیابان تست ۱")

    async with seeded_db() as s:
        orders = (await s.execute(select(Order))).scalars().all()
        items = (await s.execute(select(OrderItem))).scalars().all()
    assert len(orders) == 1
    assert orders[0].user_id == uid
    assert orders[0].total_price == 70.0  # 35 * 2
    assert items[0].quantity == 2
    assert shop._get_cart(uid) == []


async def test_orders_list_after_checkout(seeded_db):
    uid = 42
    await shop._add_to_cart(_msg(uid), 2)
    await shop._checkout(_msg(uid))
    await shop._confirm_order(_msg(uid), "آدرس")
    m = _msg(uid)
    await shop._show_orders(m)
    assert "#1" in m.answer.call_args.args[0]
