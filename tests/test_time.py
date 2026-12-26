"""زمان و مکان فروشگاه: منطقه‌ی زمانی، نیمه‌شب محلی، سقف روزانه‌ی هوش مصنوعی، و گزارش فروش."""
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import timeutil
from database import Product
from handlers import chat, sales
from payments.models import Invoice

CAIRO = ZoneInfo("Africa/Cairo")


def _ts(*args) -> int:
    return int(datetime(*args, tzinfo=CAIRO).timestamp())


def test_shop_timezone_is_fixed_utc(monkeypatch):
    assert timeutil.SHOP_TZ == UTC or str(timeutil.SHOP_TZ) == "UTC"
    assert timeutil.fmt_local(0, with_zone=True) == "1970-01-01 00:00 (UTC)"


def test_shop_timezone_env_var_cannot_change_zone(monkeypatch, caplog):
    import importlib
    monkeypatch.setenv("SHOP_TIMEZONE", "Africa/Cairo")
    with caplog.at_level("WARNING", logger="timeutil"):
        reloaded = importlib.reload(timeutil)
    assert reloaded.SHOP_TZ.key == "UTC"
    assert any("نادیده گرفته شد" in r.message for r in caplog.records)
    monkeypatch.delenv("SHOP_TIMEZONE")
    importlib.reload(timeutil)


def test_local_clock_follows_dst_of_shop_timezone(monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    summer = int(datetime(2026, 7, 1, 12, 0, tzinfo=UTC).timestamp())   # EEST = UTC+3
    winter = int(datetime(2026, 12, 1, 12, 0, tzinfo=UTC).timestamp())  # EET = UTC+2
    assert timeutil.fmt_clock(summer) == "15:00"
    assert timeutil.fmt_clock(winter) == "14:00"
    assert timeutil.fmt_local(winter, with_zone=True) == "2026-12-01 14:00 (EET)"


def test_local_midnight_is_start_of_shop_day(monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    late = _ts(2026, 12, 26, 23, 30)
    assert timeutil.local_midnight_ts(late) == _ts(2026, 12, 26, 0, 0)
    assert timeutil.local_midnight_ts(_ts(2026, 12, 26, 0, 0)) == _ts(2026, 12, 26, 0, 0)


def test_describe_now_is_fresh_and_names_zone_and_weekday(monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    text = timeutil.describe_now(_ts(2026, 12, 26, 9, 5))  # شنبه
    assert "2026-12-26 09:05" in text and "شنبه" in text
    assert "Africa/Cairo" in text and "UTC+02:00" in text
    later = timeutil.describe_now(_ts(2026, 12, 27, 9, 5))
    assert later != text


@pytest.mark.parametrize("seconds,expected", [
    (-5, "منقضی شده"), (0, "منقضی شده"), (1, "1 دقیقه"), (1500, "25 دقیقه"),
    (3600, "1 ساعت"), (3900, "1 ساعت و 5 دقیقه"),
])
def test_fmt_remaining(seconds, expected):
    assert timeutil.fmt_remaining(seconds) == expected


async def test_ai_daily_quota_resets_at_local_midnight_not_utc(tmp_path, monkeypatch):
    """Cairo است UTC+2: ساعت ۰۰:۳۰ محلی هنوز همان روز UTC است؛ سقف نباید با نیمه‌شب UTC ریست شود.

    از فاز ۵ سهمیه در دیتابیس است (دیگر _last_call/_day_calls در حافظه وجود ندارد)."""
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    monkeypatch.setattr(chat, "MAX_CALLS_PER_DAY", 1)
    monkeypatch.setattr(chat, "MIN_SECONDS_BETWEEN", 1)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    try:
        await database.init_db()
        user = 9001
        before_midnight = _ts(2026, 12, 25, 23, 30)   # ۲۱:۳۰ UTC روز ۲۵
        after_midnight = _ts(2026, 12, 26, 0, 30)     # ۲۲:۳۰ UTC همان روز UTC
        assert await chat._reserve_call(user, before_midnight) is None
        assert await chat._reserve_call(user, after_midnight) is None          # روز محلی جدید است
        assert await chat._reserve_call(user, after_midnight + 10) is not None  # همان روز محلی: سقف خورده
    finally:
        await engine.dispose()


def test_ai_prompt_carries_current_time(monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    monkeypatch.setattr(timeutil, "now_ts", lambda: _ts(2026, 12, 26, 9, 5))
    import asyncio

    async def fake_catalog():
        return "- نمونه"

    monkeypatch.setattr(chat, "_catalog_text", fake_catalog)
    prompt = asyncio.run(chat.build_system_prompt())
    assert "2026-12-26 09:05" in prompt and "Africa/Cairo" in prompt


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'time.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


async def test_sales_window_counts_by_payment_time(db, monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    now = _ts(2026, 12, 26, 12, 0)
    async with db() as s:
        s.add(Product(id=1, name="A", price=1, price_usdt_micro=1_000_000, product_type="digital", active=True))
        # ساخته شده ۲۵ ساعت پیش، ولی ۱ ساعت پیش پرداخت شده: باید در ۲۴ ساعت گذشته باشد
        s.add(Invoice(user_id=1, product_id=1, network="bsc", token="USDT", deposit_address="0x" + "a" * 40,
                      expected_micro=1_000_000, status="PAID", created_at=now - 25 * 3600,
                      expires_at=now, paid_at=now - 3600, delivered_at=now))
        # ساخته و پرداخت شده قبل از امروز: فقط در همه‌ی زمان‌ها
        s.add(Invoice(user_id=1, product_id=1, network="bsc", token="USDT", deposit_address="0x" + "a" * 40,
                      expected_micro=2_000_000, status="PAID", created_at=now - 5 * 86400,
                      expires_at=now, paid_at=now - 5 * 86400, delivered_at=now))
        await s.commit()
    report = await sales.build_sales_report(now)
    assert "۲۴ ساعت گذشته: 1 فروش" in report
    assert "امروز (از نیمه‌شب محلی): 1 فروش" in report  # ساعت ۱۲ ظهر؛ پرداخت ۱۱ صبح امروز است
    assert "2026-12-26 11:00" in report
    assert "همه‌ی زمان: 2 فروش" in report
    assert "(Africa/Cairo)" in report


async def test_sales_today_starts_at_local_midnight(db, monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    now = _ts(2026, 12, 26, 1, 0)
    async with db() as s:
        s.add(Product(id=1, name="A", price=1, price_usdt_micro=1_000_000, product_type="digital", active=True))
        s.add(Invoice(user_id=1, product_id=1, network="bsc", token="USDT", deposit_address="0x" + "a" * 40,
                      expected_micro=1_000_000, status="PAID", created_at=now - 3600,
                      expires_at=now, paid_at=_ts(2026, 12, 26, 0, 30), delivered_at=now))
        await s.commit()
    assert "امروز (از نیمه‌شب محلی): 1 فروش" in await sales.build_sales_report(now)


async def test_buyer_invoice_shows_absolute_deadline_in_shop_time(db, monkeypatch):
    """پیام صورتحساب باید ساعت پایان مهلت را به وقت محلی فروشگاه نشان دهد، نه فقط «۳۰ دقیقه»."""
    from unittest.mock import AsyncMock

    from handlers import buy
    from payments import networks
    from payments.networks import Network, Token

    monkeypatch.setattr(timeutil, "SHOP_TZ", CAIRO)
    now = _ts(2026, 12, 26, 12, 0)
    monkeypatch.setattr(timeutil, "now_ts", lambda: now)
    monkeypatch.setattr("payments.service.now_ts", lambda: now)
    monkeypatch.setattr("handlers.buy.now_ts", lambda: now)
    token = Token(symbol="USDT", address="0x55d398326f99059fF775485246999027B3197955", decimals=18)
    net = Network(key="bsc", chain_id=56, rpc_url="x", deposit_address="0x" + "ab" * 20,
                  confirmations=15, tokens=(token,))
    monkeypatch.setattr(networks, "load_networks", lambda: {"bsc": net})
    monkeypatch.setattr(buy, "load_networks", lambda: {"bsc": net})
    async with db() as s:
        s.add(Product(id=7, name="ابزار", price=1, price_usdt_micro=10_000_000, product_type="digital", active=True))
        await s.commit()

    answer = AsyncMock()
    await buy.start_purchase(answer, 42, 7, "bsc")
    text = answer.await_args.args[0]
    assert "تا 2026-12-26 12:30 (EET)" in text   # ۳۰ دقیقه بعد از ساخت، به وقت قاهره
    assert "مهلت پرداخت تا" in text and "30 دقیقه مانده" in text
