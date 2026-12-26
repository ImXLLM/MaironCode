"""فاز ۵ سهمیه AI: ماندگاری در دیتابیس، گیتینگ ۵ ثانیه، سقف روزانه، سقف بودجه، ثبت مصرف."""
import random
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import AiUsage
from handlers import chat as chat_mod
from timeutil import to_local

NOW = 1_800_000_000.0


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ai5.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    chat_mod._history.clear()
    yield factory
    await engine.dispose()


async def _row(db, user: int, now: float = NOW) -> AiUsage | None:
    day = to_local(int(now)).toordinal()
    async with db() as s:
        return (await s.execute(
            select(AiUsage).where(AiUsage.user_id == user, AiUsage.day == day))).scalar_one_or_none()


async def test_reserve_gap_and_daily_cap(db, monkeypatch):
    monkeypatch.setattr(chat_mod, "MAX_CALLS_PER_DAY", 3)
    monkeypatch.setattr(chat_mod, "MIN_SECONDS_BETWEEN", 5)
    monkeypatch.setenv("AI_BUDGET_USD_PER_DAY", "0")

    assert await chat_mod._reserve_call(11, NOW) is None
    fast = await chat_mod._reserve_call(11, NOW + 3)
    assert fast is not None and "صبر" in fast
    assert await chat_mod._reserve_call(11, NOW + 6) is None
    assert await chat_mod._reserve_call(11, NOW + 12) is None
    cap = await chat_mod._reserve_call(11, NOW + 18)
    assert cap is not None and "سقف" in cap

    row = await _row(db, 11)
    assert row is not None and row.calls == 3 and row.last_call_at == int(NOW + 12)


async def test_reserve_persists_across_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_mod, "MAX_CALLS_PER_DAY", 2)
    monkeypatch.setenv("AI_BUDGET_USD_PER_DAY", "0")
    db_path = tmp_path / "restart.db"

    async def _engine():
        e = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        f = async_sessionmaker(bind=e, expire_on_commit=False)
        monkeypatch.setattr(database, "engine", e)
        monkeypatch.setattr(database, "async_session", f)
        return e

    eng1 = await _engine()
    await database.init_db()
    assert await chat_mod._reserve_call(21, NOW) is None
    assert await chat_mod._reserve_call(21, NOW + 10) is None
    await eng1.dispose()

    eng2 = await _engine()   # ری‌استارت = موتور/پروسه تازه روی همان فایل
    try:
        blocked = await chat_mod._reserve_call(21, NOW + 20)
        assert blocked is not None and "سقف" in blocked
    finally:
        await eng2.dispose()


async def test_budget_cap_blocks_after_spend(db, monkeypatch):
    monkeypatch.setattr(chat_mod, "MAX_CALLS_PER_DAY", 100)
    monkeypatch.setattr(chat_mod, "MIN_SECONDS_BETWEEN", 5)
    monkeypatch.setenv("AI_BUDGET_USD_PER_DAY", "0.001")      # هزار میکرو-دلار
    monkeypatch.setenv("AI_PRICE_IN_PER_MTOK", "0.15")
    monkeypatch.setenv("AI_PRICE_OUT_PER_MTOK", "0.60")
    day = to_local(int(NOW)).toordinal()

    assert await chat_mod._reserve_call(31, NOW) is None
    await chat_mod._record_usage(31, day, 4000, 150)          # 690 میکرو
    assert await chat_mod._reserve_call(31, NOW + 10) is None
    await chat_mod._record_usage(31, day, 4000, 150)          # جمع: ۱۳۸۰ >= ۱۰۰۰

    blocked = await chat_mod._reserve_call(31, NOW + 20)
    assert blocked is not None and "بودجه" in blocked

    row = await _row(db, 31)
    assert row.calls == 2 and row.cost_micro == 1380
    assert row.prompt_tokens == 8000 and row.completion_tokens == 300


async def test_ai_quota_invariants_over_random_gaps(db, monkeypatch):
    """همان اینواریانت property قدیمی، روی مسیر واقعی دیتابیس با دنباله‌های تصادفی بذر-ثابت."""
    monkeypatch.setattr(chat_mod, "MAX_CALLS_PER_DAY", 7)
    monkeypatch.setattr(chat_mod, "MIN_SECONDS_BETWEEN", 5)
    monkeypatch.setenv("AI_BUDGET_USD_PER_DAY", "0")
    rnd = random.Random(42)

    for user in range(9000, 9010):
        now = int(NOW)
        last_allowed: int | None = None
        per_day: Counter = Counter()
        for _ in range(150):
            now += rnd.randint(0, 20_000)
            if await chat_mod._reserve_call(user, float(now)) is None:
                if last_allowed is not None:
                    assert now - last_allowed >= chat_mod.MIN_SECONDS_BETWEEN
                last_allowed = now
                per_day[to_local(now).toordinal()] += 1
        assert all(v <= 7 for v in per_day.values())


async def test_handler_records_usage_and_gap_rejects_second(db, monkeypatch):
    monkeypatch.setenv("AI_BUDGET_USD_PER_DAY", "0")
    calls = {"n": 0}

    class FakeClient:
        class chat:
            class completions:
                @staticmethod
                async def create(model, messages, temperature):
                    calls["n"] += 1
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="پاسخ نمونه"))],
                        usage=SimpleNamespace(prompt_tokens=4000, completion_tokens=150),
                    )

    monkeypatch.setattr(chat_mod, "client", FakeClient())
    monkeypatch.setattr(chat_mod, "OPENAI_API_KEY", "k")
    monkeypatch.setattr(chat_mod, "now_ts", lambda: int(NOW))

    def _msg(text):
        m = MagicMock()
        m.text = text
        m.from_user.id = 424242
        m.chat.id = 424242
        m.answer = AsyncMock()
        m.bot.send_chat_action = AsyncMock()
        return m

    await chat_mod.chat_handler(_msg("سلام"), MagicMock())
    assert calls["n"] == 1
    row = await _row(db, 424242)
    assert row is not None and row.calls == 1 and row.cost_micro == 690

    second = _msg("دوباره")
    await chat_mod.chat_handler(second, MagicMock())   # همان لحظه: گیتینگ ۵ ثانیه رد می‌کند
    assert calls["n"] == 1
    assert "صبر" in second.answer.await_args.args[0]
