"""پشتیبانی، خریدهای من، و گزارش فروش."""
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import Product
from handlers import keyboards as kb
from handlers import purchases, sales, support
from payments.models import Invoice

OWNER = 555001
BUYER = 777001


def _state():
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))


def _msg(text=None, user_id=BUYER):
    m = MagicMock()
    m.text = text
    m.from_user.id = user_id
    m.from_user.full_name = "Ali"
    m.from_user.username = "ali"
    m.chat.id = user_id
    m.message_id = 10
    m.answer = AsyncMock()
    m.bot = MagicMock()
    m.bot.send_message = AsyncMock()
    m.bot.forward_message = AsyncMock()
    return m


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'e.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


@pytest.fixture
def owner_env(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))


def _texts(markup):
    return [b.text for row in markup.keyboard for b in row]


def test_buyer_menu_has_purchases_and_support(owner_env):
    texts = _texts(kb.main_menu_keyboard(BUYER))
    assert kb.BTN_PURCHASES in texts and kb.BTN_SUPPORT in texts
    assert kb.BTN_SALES not in texts


def test_owner_menu_has_sales(owner_env):
    assert kb.BTN_PANEL in _texts(kb.main_menu_keyboard(OWNER))
    assert kb.BTN_SALES in _texts(kb.panel_keyboard())


@pytest.mark.asyncio
async def test_support_forwards_to_owner_and_clears(db, owner_env):
    st = _state()
    await support.start_support(_msg(kb.BTN_SUPPORT), st)
    assert await st.get_state() == kb.Support.waiting.state
    m = _msg("قفل شدم")
    await support.forward_to_owner(m, st)
    sent = m.bot.send_message.await_args
    assert sent.args[0] == OWNER
    assert str(BUYER) in sent.args[1]
    m.bot.forward_message.assert_awaited_once()
    assert await st.get_state() is None


@pytest.mark.asyncio
async def test_support_cancel_with_back_button(owner_env):
    st = _state()
    await support.start_support(_msg(kb.BTN_SUPPORT), st)
    await support.cancel_support(_msg(kb.BTN_BACK), st)
    assert await st.get_state() is None


@pytest.mark.asyncio
async def test_reply_only_for_owner(db, owner_env):
    cmd = MagicMock(args=f"{BUYER} سلام")
    bot = MagicMock(send_message=AsyncMock())
    intruder = _msg()
    await support.cmd_reply(intruder, cmd, bot)
    bot.send_message.assert_not_awaited()
    owner_msg = _msg(user_id=OWNER)
    await support.cmd_reply(owner_msg, cmd, bot)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == BUYER


@pytest.fixture
async def sales_db(db):
    async with database.async_session() as s:
        p = Product(name="دژبان", description="", price=1, currency="USDT", stock=0, active=True,
                    product_type="digital", price_usdt_micro=1_000_000)
        s.add(p)
        await s.flush()
        now = int(time.time())
        s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=999_000, status="PAID",
                      created_at=now, expires_at=now + 60, delivered_at=now))
        s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=500_000, status="PAID",
                      created_at=now, expires_at=now + 60, delivered_at=None))
        s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=900_000, status="PENDING",
                      created_at=now, expires_at=now + 60))
        await s.commit()
    return db


@pytest.mark.asyncio
async def test_purchases_lists_only_paid_for_user(sales_db, owner_env):
    m = _msg(kb.BTN_PURCHASES)
    await purchases.show_purchases(m, _state())
    assert m.answer.await_count == 2  # دو خرید PAID، معلق نشان داده نمی‌شود


@pytest.mark.asyncio
async def test_redeliver_refuses_other_users_invoice(sales_db, owner_env, monkeypatch):
    async with database.async_session() as s:
        inv = (await s.execute(select(Invoice).limit(1))).scalars().one()
        inv_id = inv.id
    sender = AsyncMock()
    monkeypatch.setattr(purchases, "_send_product", sender)
    cb = MagicMock(data=f"redl:{inv_id}", from_user=MagicMock(id=999999), answer=AsyncMock(), message=MagicMock())
    await purchases.redeliver(cb)
    sender.assert_not_awaited()
    assert cb.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_sales_report_owner_only(sales_db, owner_env):
    intruder = _msg(kb.BTN_SALES)
    await sales.sales_report(intruder, _state())
    assert "فقط برای مالک" in intruder.answer.await_args.args[0]

    m = _msg(kb.BTN_SALES, user_id=OWNER)
    await sales.sales_report(m, _state())
    text = m.answer.await_args.args[0]
    assert "همه‌ی زمان: 2 فروش" in text
    assert "تحویل‌نشده: 1" in text and "شماره فاکتور:" in text
    assert "1.499000" in text  # 0.999 + 0.5 USDT


@pytest.mark.asyncio
async def test_sales_report_rules(sales_db, owner_env):
    from handlers import sales as sales_mod

    async with database.async_session() as s:
        p = (await s.execute(select(Product).limit(1))).scalars().one()
        now = int(time.time())
        s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=100_000, status="EXPIRED",
                      created_at=now, expires_at=now + 60))
        s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=200_000, status="PAID",
                      created_at=now - 10 * 86_400, expires_at=now, delivered_at=now))  # قدیمی‌تر از ۷ روز
        await s.commit()

    text = await sales_mod.build_sales_report(now=now)
    assert "همه‌ی زمان: 3 فروش، درآمد 1.699000 USDT" in text
    assert "۷ روز گذشته: 2 فروش" in text
    assert "۲۴ ساعت گذشته: 2 فروش" in text
    assert "منقضی‌شده (پرداخت نشده): 1" in text
    assert "پرفروش‌ترین محصول‌ها" in text and "دژبان: 3 فروش" in text
    assert "میانگین هر فروش: 0.566333 USDT" in text
    assert len(text) <= 4000


@pytest.mark.asyncio
async def test_sales_report_empty_db(db, owner_env):
    from handlers import sales as sales_mod

    text = await sales_mod.build_sales_report()
    assert "هنوز فروشی ثبت نشده است." in text
    assert "همه‌ی زمان: 0 فروش" in text
