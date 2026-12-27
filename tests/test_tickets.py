"""تیکت‌های پشتیبانی و پنل مدیریت: جریان کامل خریدار ↔ مالک."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

import database
from database import SupportMessage, SupportTicket
from handlers import keyboards as kb
from handlers import panel, support
from payments.models import Invoice

OWNER = 555010
BUYER = 777010
OTHER = 777011


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


@pytest.fixture
def owner_env(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))


def _state():
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))


def _msg(text=None, user_id=BUYER):
    m = MagicMock()
    m.text = text
    m.caption = None
    m.from_user.id = user_id
    m.from_user.full_name = "Ali"
    m.from_user.username = "ali"
    m.chat.id = user_id
    m.message_id = 5
    m.answer = AsyncMock()
    m.bot = MagicMock()
    m.bot.send_message = AsyncMock()
    m.bot.forward_message = AsyncMock()
    return m


def _cb(data, user_id=OWNER):
    c = MagicMock()
    c.data = data
    c.from_user.id = user_id
    c.answer = AsyncMock()
    c.message = MagicMock()
    c.message.answer = AsyncMock()
    c.message.edit_reply_markup = AsyncMock()
    c.bot = MagicMock()
    c.bot.send_message = AsyncMock()
    return c


async def _status(tid):
    async with database.async_session() as s:
        return (await s.get(SupportTicket, tid)).status


async def _count_msgs(tid):
    async with database.async_session() as s:
        return len((await s.execute(select(SupportMessage).where(SupportMessage.ticket_id == tid))).scalars().all())


@pytest.mark.asyncio
async def test_buyer_message_opens_ticket_and_notifies_owner(db, owner_env):
    st = _state()
    await support.start_support(_msg(kb.BTN_SUPPORT), st)
    m = _msg("فایلم باز نمی‌شود")
    await support.forward_to_owner(m, st)
    assert await st.get_state() is None
    m.bot.forward_message.assert_awaited_once()
    header = m.bot.send_message.await_args
    assert header.args[0] == OWNER and "🎫 تیکت #1" in header.args[1]
    assert header.kwargs["reply_markup"] is not None
    assert await _status(1) == support.OPEN and await _count_msgs(1) == 1


@pytest.mark.asyncio
async def test_second_message_stays_in_same_ticket(db, owner_env):
    for text in ("سلام", "هنوز مشکل دارم"):
        st = _state()
        await support.start_support(_msg(kb.BTN_SUPPORT), st)
        await support.forward_to_owner(_msg(text), st)
    async with database.async_session() as s:
        assert len((await s.execute(select(SupportTicket))).scalars().all()) == 1
    assert await _count_msgs(1) == 2


@pytest.mark.asyncio
async def test_owner_reply_goes_to_buyer_and_marks_answered(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", "ali", "سوال")
    st = _state()
    await st.set_state(support.OwnerReply.waiting)
    await st.update_data(ticket_id=1)
    m = _msg("جواب من", user_id=OWNER)
    await support.send_owner_reply(m, st)
    sent = m.bot.send_message.await_args
    assert sent.args[0] == BUYER and "جواب من" in sent.args[1]
    assert await st.get_state() is None
    assert await _status(1) == support.ANSWERED


@pytest.mark.asyncio
async def test_deliver_sends_to_buyer_with_close_button(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    bot = MagicMock(send_message=AsyncMock())
    assert await support.deliver_to_ticket(bot, 1, "جواب") is True
    args = bot.send_message.await_args
    assert args.args[0] == BUYER and "جواب" in args.args[1]
    assert args.kwargs["reply_markup"] is not None
    assert await _status(1) == support.ANSWERED


@pytest.mark.asyncio
async def test_failed_delivery_is_not_recorded(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    bot = MagicMock(send_message=AsyncMock(side_effect=RuntimeError("blocked")))
    assert await support.deliver_to_ticket(bot, 1, "جواب") is False
    assert await _count_msgs(1) == 1 and await _status(1) == support.OPEN


@pytest.mark.asyncio
async def test_canned_reply_index_is_validated(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    bad = _cb("sk:1:99")
    await support.send_canned(bad)
    bad.bot.send_message.assert_not_awaited()
    good = _cb("sk:1:0")
    good.bot = MagicMock(send_message=AsyncMock())
    await support.send_canned(good)
    assert good.bot.send_message.await_args.args[1].endswith(support.CANNED_REPLIES[0])


@pytest.mark.asyncio
async def test_owner_only_callbacks_reject_buyer(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    intruder = _cb("sx:1", user_id=BUYER)
    await support.owner_close(intruder)
    assert await _status(1) == support.OPEN
    assert intruder.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_buyer_can_close_only_own_ticket(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    stranger = _cb("bc:1", user_id=OTHER)
    await support.buyer_close(stranger)
    assert await _status(1) == support.OPEN
    owner_btn = _cb("bc:1", user_id=BUYER)
    await support.buyer_close(owner_btn)
    assert await _status(1) == support.CLOSED


@pytest.mark.asyncio
async def test_new_message_after_close_opens_new_ticket(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "اول")
    await support.set_status(1, support.CLOSED)
    tid = await support.record_buyer_message(BUYER, "Ali", None, "دوم")
    assert tid == 2 and await _status(1) == support.CLOSED and await _status(2) == support.OPEN


@pytest.mark.asyncio
async def test_close_notifies_buyer(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    cb = _cb("sx:1")
    await support.owner_close(cb)
    assert await _status(1) == support.CLOSED
    assert cb.bot.send_message.await_args.args[0] == BUYER


@pytest.mark.asyncio
async def test_thread_render_shows_both_sides(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", "ali", "سوال من")
    await support.record_owner_message(1, "جواب من")
    text = await support.render_thread(1)
    assert "🎫 تیکت #1" in text and "👤 خریدار" in text and "🛠 مالک" in text
    assert "سوال من" in text and "جواب من" in text
    assert await support.render_thread(999) is None


@pytest.mark.asyncio
async def test_parse_ticket_id_rejects_garbage():
    assert support.parse_ticket_id("sr:12") == 12
    assert support.parse_ticket_id("sr:abc") is None
    assert support.parse_ticket_id("sr") is None
    assert support.parse_ticket_id(None) is None


@pytest.mark.asyncio
async def test_panel_is_owner_only(db, owner_env):
    m = _msg(kb.BTN_PANEL)
    await panel.open_panel(m, _state())
    assert "فقط برای مالک" in m.answer.await_args.args[0]
    owner = _msg(kb.BTN_PANEL, user_id=OWNER)
    await panel.open_panel(owner, _state())
    assert owner.answer.await_args.args[0].startswith("🛠 پنل مدیریت")
    assert "باقی‌مانده" in owner.answer.await_args.args[0]  # حجم باقی‌مانده همیشه جلوی چشم مالک است


@pytest.mark.asyncio
async def test_open_tickets_list_for_owner(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "یک")
    await support.record_buyer_message(OTHER, "Sara", None, "دو")
    await support.set_status(2, support.CLOSED)
    m = _msg(kb.BTN_TICKETS, user_id=OWNER)
    await panel.list_open_tickets(m, _state())
    text = m.answer.await_args.args[0]
    assert "منتظر پاسخ: 1" in text


@pytest.mark.asyncio
async def test_lookup_reports_tickets_and_purchases(db, owner_env):
    await support.record_buyer_message(BUYER, "Ali", None, "سوال")
    async with database.async_session() as s:
        s.add(Invoice(user_id=BUYER, product_id=None, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=2_000_000, status="PAID",
                      created_at=1, expires_at=2))
        await s.commit()
    st = _state()
    await st.set_state(kb.Lookup.waiting)
    m = _msg(str(BUYER), user_id=OWNER)
    await panel.run_lookup(m, st)
    text = m.answer.await_args.args[0]
    assert "خرید موفق: 1 سفارش" in text and "2.000000 USDT" in text
    assert "تیکت: 1 کل، 1 باز" in text
    assert await st.get_state() is None


@pytest.mark.asyncio
async def test_lookup_rejects_non_numeric(db, owner_env):
    st = _state()
    await st.set_state(kb.Lookup.waiting)
    m = _msg("ali", user_id=OWNER)
    await panel.run_lookup(m, st)
    assert "فقط عدد" in m.answer.await_args.args[0]


def test_owner_buttons_hidden_from_buyers_and_panel_has_new_actions(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    buyer_texts = [b.text for r in kb.main_menu_keyboard(BUYER).keyboard for b in r]
    for btn in (kb.BTN_TICKETS, kb.BTN_LOOKUP, kb.BTN_PANEL):
        assert btn not in buyer_texts
    panel_texts = [b.text for r in kb.panel_keyboard().keyboard for b in r]
    assert kb.BTN_TICKETS in panel_texts and kb.BTN_LOOKUP in panel_texts
