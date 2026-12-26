"""فاز ۷ مانیتورینگ: هشدار کهنگی ضربان (یک‌بار در هر دوره + بازیابی)، متریک RPC، دستور /status."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import monitoring
from database import Product
from handlers import panel
from monitoring import Watchdog
from payments.health import record_beat
from payments.models import Invoice
from payments.rpc import METRICS, RpcClient, RpcUnavailable
from payments.usdt import format_micro
from timeutil import now_ts

OWNER = 555007


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ph7.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await database.init_db()
    METRICS.reset()
    yield factory
    await engine.dispose()


def _bot():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    return bot


def _texts(bot, needle: str) -> list[str]:
    return [c.args[1] for c in bot.send_message.await_args_list if needle in c.args[1]]


async def test_payment_stale_alerts_once_then_recovers(db, monkeypatch):
    monkeypatch.setattr(monitoring, "load_networks", lambda: {"bsc": object()})
    now = now_ts()
    await record_beat(now - 1000)                    # آخرین ضربان پرداخت ۱۰۰۰ ثانیه پیش
    bot = _bot()
    wd = Watchdog(bot, OWNER, started_at=now - 1000)

    await wd.check_once(now)                         # آستانه ۱۲۰ رد شده → هشدار
    assert len(_texts(bot, "حلقه پرداخت")) == 1
    assert "هشدار مانیتورینگ" in _texts(bot, "حلقه پرداخت")[0]

    await wd.check_once(now + 10)                    # همان دوره‌ی کهنگی → تکرار نه
    assert len(_texts(bot, "حلقه پرداخت")) == 1

    await record_beat(now + 20, error="network down")   # حلقه برگشت ولی تیک‌ها هنوز خطادارند
    await wd.check_once(now + 20)
    assert len([t for t in _texts(bot, "حلقه پرداخت") if "عادی" in t]) == 1

    await wd.check_once(now + 5000)                  # کهنگی دوباره → هشدار تازه
    assert len([t for t in _texts(bot, "حلقه پرداخت") if "هشدار" in t]) == 2


async def test_no_alert_when_payments_not_configured(db, monkeypatch):
    monkeypatch.setattr(monitoring, "load_networks", lambda: {})
    now = now_ts()
    await record_beat(now - 10_000)
    bot = _bot()
    wd = Watchdog(bot, OWNER, started_at=now - 10_000)
    await wd.check_once(now)
    assert _texts(bot, "حلقه پرداخت") == []          # حلقه‌ای نیست که مرده باشد


async def test_backup_db_stale_alerts(db, monkeypatch):
    monkeypatch.setattr(monitoring, "load_networks", lambda: {})
    now = now_ts()
    await record_beat(now - 90_000, name="backup_db")   # آخرین بک‌آپ موفق ۲۵ ساعت پیش
    bot = _bot()
    wd = Watchdog(bot, OWNER, started_at=now - 90_000)
    await wd.check_once(now)
    assert len(_texts(bot, "بک‌آپ ساعتی دیتابیس")) == 1

    await record_beat(now, name="backup_db")            # بک‌آپ تازه موفق
    await wd.check_once(now)
    assert len(_texts(bot, "به حالت عادی برگشت")) == 1


async def test_never_beat_uses_watchdog_start_as_grace(db, monkeypatch):
    monkeypatch.setattr(monitoring, "load_networks", lambda: {"bsc": object()})
    now = now_ts()
    bot = _bot()
    wd = Watchdog(bot, OWNER, started_at=now)
    await wd.check_once(now + 60)                    # داخل مهلت بوت ← ساکت
    assert _texts(bot, "حلقه پرداخت") == []
    await wd.check_once(now + 121)                   # از آستانه ۱۲۰ گذشت ← هشدار
    assert len(_texts(bot, "حلقه پرداخت")) == 1


def _rpc_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == "a":
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x1"})
    if host == "b":
        return httpx.Response(429, json={})
    if host == "d":
        return httpx.Response(400, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32600}})
    return httpx.Response(500, json={})


async def _noop_sleep(*_args):
    return None


async def _client(url: str) -> RpcClient:
    return RpcClient([url], client=httpx.AsyncClient(transport=httpx.MockTransport(_rpc_handler)),
                     attempts_per_url=1, sleep=_noop_sleep)


async def test_rpc_metrics_count_ok_rl_fail(db):
    c = await _client("http://a")
    assert await c.chain_id() == 1
    await c.aclose()

    c = await _client("http://b")                    # ۴۲۹: محدودیت نرخ
    with pytest.raises(RpcUnavailable):
        await c.chain_id()
    await c.aclose()

    c = await _client("http://c")                    # ۵۰۰: شکست عمومی
    with pytest.raises(RpcUnavailable):
        await c.chain_id()
    await c.aclose()

    c = await _client("http://d")                    # ۴۰۰ دائمی: fail شمرده می‌شود و RuntimeError می‌دهد
    with pytest.raises(RuntimeError):
        await c.chain_id()
    await c.aclose()

    snap = METRICS.snapshot()
    assert snap["http://a"] == {"ok": 1, "fail": 0, "rl": 0}
    assert snap["http://b"] == {"ok": 0, "fail": 0, "rl": 1}
    assert snap["http://c"] == {"ok": 0, "fail": 1, "rl": 0}
    assert snap["http://d"] == {"ok": 0, "fail": 1, "rl": 0}


async def test_rpc_cut_alerts_via_last_ok(db, monkeypatch):
    """معیار قبول فاز ۷: قطع مصنوعی RPC ← تیک‌ها می‌چرخند و خطا می‌دهند (last_beat تازه،
    last_ok کهنه) و هشدار در اولین بررسی پس از آستانه‌ی ۹۰ ثانیه صادر می‌شود."""
    monkeypatch.setattr(monitoring, "load_networks", lambda: {"bsc": object()})
    now = now_ts()
    await record_beat(now - 200)                                   # آخرین تیک موفق ۲۰۰ ثانیه پیش
    await record_beat(now - 10, error="scan failed on bsc: RPC unavailable")  # ولی حلقه زنده است
    bot = _bot()
    wd = Watchdog(bot, OWNER, started_at=now - 200)
    await wd.check_once(now)
    assert len(_texts(bot, "آخرین اجرای موفق پرداخت")) == 1
    assert _texts(bot, "حلقه پرداخت") == []                        # حلقه نمرده؛ فقط اجرا موفق نیست


async def test_rpc_daily_log_emitted_and_pruned(db, monkeypatch, caplog):
    monkeypatch.setattr(monitoring, "load_networks", lambda: {})
    from timeutil import to_local

    prev_day = to_local(now_ts() - 90_000).toordinal()
    METRICS.record("http://a", "ok", day=prev_day)
    METRICS.record("http://a", "fail", day=prev_day)
    METRICS.record("http://a", "fail", day=prev_day)
    METRICS.record("http://a", "rl", day=prev_day)

    wd = Watchdog(_bot(), OWNER, started_at=now_ts() - 90_000)
    wd._rpc_day = prev_day                           # وانمود کن پروسه از دیروز روشن است
    with caplog.at_level("INFO", logger="monitoring"):
        await wd.check_once()                        # امروز ≠ دیروز ← لاگ تجمیعی دیروز
    assert f"rpc_metrics day={prev_day} url=http://a ok=1 fail=2 rl=1" in caplog.text
    assert METRICS.snapshot(prev_day) == {}          # دیروز prune شد


async def test_status_command_owner(db, monkeypatch):
    now = now_ts()
    await record_beat(now - 10)
    await record_beat(now - 600, name="backup_db")

    async with db() as s:
        prod = Product(name="x", description="", price=1, currency="USDT", stock=0, active=True,
                       product_type="digital", price_usdt_micro=1_000_000)
        s.add(prod)
        await s.flush()

        def _inv(**kw):
            base = dict(user_id=777007, product_id=prod.id, network="bsc", token="USDT",
                        deposit_address="0x" + "2" * 40, expected_micro=999_000, status="PAID",
                        created_at=1, expires_at=2, delivered_at=None, delivery_attempts=0)
            base.update(kw)
            return Invoice(**base)

        s.add(_inv(delivery_attempts=5))                          # گیرکرده ← شمرده شود
        s.add(_inv(delivery_attempts=5, delivered_at=123))        # تحویل شده ← نه
        s.add(_inv(delivery_attempts=2))                          # زیر سقف ← نه
        await s.commit()

    async def fake_balances(_nets):
        return [SimpleNamespace(network="bsc", token="USDT", micro=1_500_000, error=None)]

    monkeypatch.setattr(panel, "read_balances", fake_balances)
    monkeypatch.setattr(panel, "load_networks", lambda: {"bsc": object()})

    message = MagicMock()
    message.from_user = SimpleNamespace(id=OWNER)
    message.answer = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()
    await panel.cmd_status(message, state)

    text = message.answer.await_args.args[0]
    assert "وضعیت فروشگاه" in text
    assert "گیرکرده: 1" in text
    assert "بک‌آپ دیتابیس" in text
    assert f"bsc USDT: {format_micro(1_500_000)} USDT" in text


async def test_status_command_denied_for_non_owner(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    message = MagicMock()
    message.from_user = SimpleNamespace(id=999999)
    message.answer = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()
    await panel.cmd_status(message, state)
    assert "فقط برای مالک" in message.answer.await_args.args[0]
