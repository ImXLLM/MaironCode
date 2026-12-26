"""فاز ۶: FSM ماندگار روی دیتابیس، خطای سراسری، تراتل تلگرام، لاگ ساخت‌یافته پرداخت."""
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Dispatcher, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.test import BotTestEnvironment
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import fsm_storage
from database import FsmState, Product
from fsm_storage import DatabaseStorage
from handlers.buy import PayHash
from main import _global_error_handler
from payments import worker
from payments.models import Invoice
from ratelimit import AsyncTokenBucket, ThrottleMiddleware

KEY = StorageKey(bot_id=999, chat_id=555, user_id=777)


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ph6.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


async def _row_count(db, user_id: int = 777) -> int:
    async with db() as s:
        return (await s.execute(
            select(func.count()).select_from(FsmState).where(FsmState.user_id == user_id))).scalar_one()


async def test_storage_roundtrip_state_and_data(db):
    ctx = FSMContext(storage=DatabaseStorage(), key=KEY)
    await ctx.set_state(PayHash.waiting)
    await ctx.update_data(invoice_id=42, extra_file_ids=["a", "b"], image_path=None)

    assert await ctx.get_state() == PayHash.waiting.state
    assert await ctx.get_value("invoice_id") == 42
    data = await ctx.get_data()
    assert data["extra_file_ids"] == ["a", "b"] and data["image_path"] is None
    assert await _row_count(db) == 1


async def test_clear_deletes_row(db):
    ctx = FSMContext(storage=DatabaseStorage(), key=KEY)
    await ctx.set_state(PayHash.waiting)
    await ctx.update_data(invoice_id=7)
    await ctx.clear()

    assert await ctx.get_state() is None
    assert await ctx.get_data() == {}
    assert await _row_count(db) == 0   # جدول با ردیف خالی باد نمی‌کند


async def test_set_data_empty_during_state_keeps_row(db):
    ctx = FSMContext(storage=DatabaseStorage(), key=KEY)
    await ctx.set_state(PayHash.waiting)
    await ctx.update_data(invoice_id=7)
    await ctx.set_data({})   # ریست data وسط فلو: state باید بماند

    assert await ctx.get_state() == PayHash.waiting.state
    assert await ctx.get_data() == {}
    assert await _row_count(db) == 1


async def test_non_json_data_fails_loudly(db):
    ctx = FSMContext(storage=DatabaseStorage(), key=KEY)
    with pytest.raises(TypeError):
        await ctx.update_data(bad=object())


async def test_fsm_survives_restart(tmp_path, monkeypatch):
    """ری‌استارت = ذخیره‌ساز و موتور تازه روی همان فایل؛ مکالمه نباید پاک شود."""
    db_file = tmp_path / "restart6.db"

    async def _bind():
        e = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        f = async_sessionmaker(bind=e, expire_on_commit=False)
        monkeypatch.setattr(database, "engine", e)
        monkeypatch.setattr(database, "async_session", f)
        return e

    eng1 = await _bind()
    await database.init_db()
    ctx1 = FSMContext(storage=DatabaseStorage(), key=KEY)
    await ctx1.set_state(PayHash.waiting)
    await ctx1.update_data(invoice_id=1234)
    await eng1.dispose()

    eng2 = await _bind()
    try:
        ctx2 = FSMContext(storage=DatabaseStorage(), key=KEY)   # پروسه‌ی تازه
        assert await ctx2.get_state() == PayHash.waiting.state
        assert await ctx2.get_value("invoice_id") == 1234
    finally:
        await eng2.dispose()


async def test_keys_are_isolated(db):
    storage = DatabaseStorage()
    a = FSMContext(storage=storage, key=KEY)
    b = FSMContext(storage=storage, key=StorageKey(bot_id=999, chat_id=555, user_id=778))
    c = FSMContext(storage=storage, key=StorageKey(bot_id=999, chat_id=556, user_id=777, thread_id=9))
    await a.set_state(PayHash.waiting)
    await a.update_data(invoice_id=1)
    await b.update_data(invoice_id=2)
    await c.update_data(invoice_id=3)

    assert await a.get_value("invoice_id") == 1
    assert await b.get_value("invoice_id") == 2
    assert await b.get_state() is None
    assert await c.get_value("invoice_id") == 3
    await a.clear()
    assert await b.get_value("invoice_id") == 2   # پاک‌سازی یکی، دیگری دست‌نخورده


async def test_error_handler_logs_and_notifies_user(caplog):
    message = MagicMock()
    message.from_user = SimpleNamespace(id=777)
    message.chat = SimpleNamespace(id=555)
    message.answer = AsyncMock()
    update = SimpleNamespace(update_id=42, message=message, callback_query=None,
                             from_user=SimpleNamespace(id=777))
    event = SimpleNamespace(exception=ValueError("boom"), update=update)

    with caplog.at_level("ERROR", logger="bot.errors"):
        assert await _global_error_handler(event) is True   # هندل شد؛ dispatcher ادامه می‌دهد

    message.answer.assert_awaited_once()
    assert "خطایی" in message.answer.await_args.args[0]
    assert "update_id=42" in caplog.text and "user_id=777" in caplog.text
    assert "boom" in caplog.text


def _mk_update(user_id: int, text: str, mid: int) -> Update:
    return Update(update_id=mid, message=Message(
        message_id=mid, date=datetime.now(),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="T"), text=text))


async def test_broken_handler_does_not_kill_bot(db):
    router = Router()

    @router.message(Command("boom"))
    async def boom(message: Message) -> None:
        raise RuntimeError("intentional")

    @router.message(Command("ok"))
    async def ok(message: Message) -> None:
        await message.answer("زنده")

    dp6 = Dispatcher(storage=DatabaseStorage())
    dp6.include_router(router)
    dp6.errors.register(_global_error_handler)

    async with BotTestEnvironment(dispatcher=dp6) as env:
        env.add_user(id=31337)
        env.add_private_chat(31337)
        await env.feed(_mk_update(31337, "/boom", 5001))
        out = await env.wait_for_message_in(31337)
        assert "خطایی" in list(out.values())[-1].text   # کاربر پیام مودبانه گرفت

        await env.feed(_mk_update(31337, "/ok", 6001))     # فاصله‌ی هزارتایی: آیدی پاسخ بات نباید بخورد
        out = await env.wait_for_message_in(31337)
        assert "زنده" in list(out.values())[-1].text


async def test_main_dispatcher_uses_database_storage():
    import main

    assert isinstance(main.dp.storage, fsm_storage.DatabaseStorage)


async def test_throttle_middleware_drops_rapid_repeat():
    calls = []

    async def handler(event, data):
        calls.append(event)
        return "ok"

    def ev(user: int):
        return SimpleNamespace(event=SimpleNamespace(
            from_user=SimpleNamespace(id=user), chat=SimpleNamespace(id=user)))

    off = ThrottleMiddleware(min_interval=0)
    assert await off(handler, ev(1), {}) == "ok"
    assert await off(handler, ev(1), {}) == "ok"       # خاموش: هر دو رد شدند

    on = ThrottleMiddleware(min_interval=60)
    assert await on(handler, ev(2), {}) == "ok"
    assert await on(handler, ev(2), {}) is None        # تکراری سریع: drop
    assert await on(handler, ev(3), {}) == "ok"        # کاربر دیگر تحت تأثیر نیست
    assert len(calls) == 4


async def test_token_bucket_paces_acquires():
    with pytest.raises(ValueError):
        AsyncTokenBucket(0)
    bucket = AsyncTokenBucket(rate_per_sec=20, capacity=1)
    start = time.monotonic()
    for _ in range(3):
        await bucket.acquire()
    assert time.monotonic() - start >= 0.07   # دو توکن بعدی در ۲۰/s دست‌کم ~۰.۱ ثانیه طول می‌کشد


async def test_delivery_failure_log_has_invoice_and_user_ids(db, monkeypatch, caplog):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "555004")
    async with db() as s:
        prod = Product(name="x", description="", price=1, currency="USDT", stock=0, active=True,
                       product_type="digital", price_usdt_micro=1_000_000,
                       file_path="/nonexistent/missing.zip", file_size=100)
        s.add(prod)
        await s.flush()
        inv = Invoice(user_id=777004, product_id=prod.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=999_000, status="PAID",
                      created_at=1, expires_at=2)
        s.add(inv)
        await s.commit()
        inv_id = inv.id

    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()
    with caplog.at_level("WARNING", logger="payments"):
        assert await worker.deliver_paid(bot, now=10_000) == 0

    assert f"invoice_id={inv_id}" in caplog.text
    assert "user_id=777004" in caplog.text
    assert "attempts=" in caplog.text
