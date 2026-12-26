"""ضربان worker: وضعیت OK / STALE / NEVER، ثبت خطا، و نمایش در پنل."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from handlers import keyboards as kb
from handlers import panel
from payments import health, worker
from payments.models import WorkerHeartbeat

OWNER = 555070
NOW = 100_000


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'h.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


def test_classify_states():
    assert health.classify(None, NOW) == "NEVER"
    fresh = WorkerHeartbeat(name="payments", last_beat=NOW - 10)
    assert health.classify(fresh, NOW) == "OK"
    old = WorkerHeartbeat(name="payments", last_beat=NOW - health.STALE_SECS - 1)
    assert health.classify(old, NOW) == "STALE"


@pytest.mark.asyncio
async def test_error_is_kept_until_next_clean_run(db):
    await health.record_beat(NOW, error=None)
    await health.record_beat(NOW + 15, error="bsc: RPC down")
    st = await health.read_status(NOW + 16)
    assert st.state == "OK" and st.last_ok == NOW and st.last_error == "bsc: RPC down"
    await health.record_beat(NOW + 30, error=None)
    st = await health.read_status(NOW + 31)
    assert st.last_ok == NOW + 30 and st.last_error is None


@pytest.mark.asyncio
async def test_status_goes_stale_without_beats(db):
    await health.record_beat(NOW)
    assert (await health.read_status(NOW + health.STALE_SECS + 5)).state == "STALE"


@pytest.mark.asyncio
async def test_payment_tick_records_beat_and_network_errors(db, monkeypatch):
    monkeypatch.setattr(worker, "deliver_paid", AsyncMock(return_value=0))
    monkeypatch.setattr(worker, "settle_tick", AsyncMock(side_effect=RuntimeError("chain down")))
    monkeypatch.setattr(worker, "RpcClient", lambda urls, **_kw: MagicMock(aclose=AsyncMock()))
    nets = {"bsc": MagicMock(rpc_urls=("https://x",))}
    await worker.payment_tick(MagicMock(), nets)
    st = await health.read_status(int(__import__("time").time()))
    assert st.state == "OK" and "bsc: chain down" in st.last_error


@pytest.mark.asyncio
async def test_panel_health_is_owner_only_and_shows_state(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await health.record_beat(int(__import__("time").time()))
    st = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))

    intruder = MagicMock(text=kb.BTN_HEALTH, answer=AsyncMock())
    intruder.from_user.id = 1
    await panel.show_health(intruder, st)
    assert "فقط برای مالک" in intruder.answer.await_args.args[0]

    owner = MagicMock(text=kb.BTN_HEALTH, answer=AsyncMock())
    owner.from_user.id = OWNER
    await panel.show_health(owner, st)
    assert "OK" in owner.answer.await_args.args[0]


def test_health_button_in_panel_only(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    buyer = [b.text for r in kb.main_menu_keyboard(1).keyboard for b in r]
    assert kb.BTN_HEALTH not in buyer
    assert kb.BTN_HEALTH in [b.text for r in kb.panel_keyboard().keyboard for b in r]
