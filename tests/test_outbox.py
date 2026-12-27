"""صف تحویل: ادعا قبل از ارسال، ثبت هر موفقیت بلافاصله، و عدم ارسال دوباره‌ی ادعای نامشخص."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import Product
from payments import worker
from payments.models import Invoice

BUYER = 777060
OWNER = 555060
NOW = 10_000


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'o.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await database.init_db()
    async with factory() as s:
        p = Product(name="دژبان", description="", price=1, currency="USDT", stock=0, active=True,
                    product_type="digital", price_usdt_micro=1_000_000, file_path="x")
        s.add(p)
        await s.flush()
        for _ in range(3):
            s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                          deposit_address="0x" + "1" * 40, expected_micro=999_000 - _, status="PAID",
                          created_at=1, expires_at=2))
        await s.commit()
    yield factory
    await engine.dispose()


def _bot():
    sent = []

    class Bot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    return Bot(), sent


async def _rows(factory):
    async with factory() as s:
        return (await s.execute(select(Invoice).order_by(Invoice.id))).scalars().all()


@pytest.mark.asyncio
async def test_claim_is_committed_before_send(db, monkeypatch):
    """در لحظه‌ی هر ارسال، دقیقاً یک فاکتور ادعا شده و تحویل‌نشده است (همان که الان فرستاده می‌شود)."""
    observed = []

    async def send(bot, user_id, product, **_kw):
        async with db() as s:
            claimed = (await s.execute(select(Invoice).where(
                Invoice.delivery_claimed_at.is_not(None), Invoice.delivered_at.is_(None)))).scalars().all()
            observed.append(len(claimed))

    monkeypatch.setattr(worker, "_send_product", send)
    bot, _ = _bot()
    await worker.deliver_paid(bot, now=NOW)
    assert observed == [1, 1, 1]


@pytest.mark.asyncio
async def test_each_success_is_committed_immediately(db, monkeypatch):
    calls = {"n": 0}

    async def send(bot, user_id, product, **_kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt  # محاکات کرش وسط کار (BaseException، نه خطای عادی)

    monkeypatch.setattr(worker, "_send_product", send)
    bot, _ = _bot()
    with pytest.raises(KeyboardInterrupt):
        await worker.deliver_paid(bot, now=NOW)

    rows = await _rows(db)
    assert rows[0].delivered_at == NOW and rows[0].delivery_claimed_at is None  # اولی ثبت شد
    assert rows[1].delivered_at is None and rows[1].delivery_claimed_at == NOW  # دومی ادعا شده، نامشخص
    assert rows[2].delivery_claimed_at is None and rows[2].delivered_at is None  # سومی هنوز دست‌نخورده


@pytest.mark.asyncio
async def test_stale_claim_is_never_resent_and_owner_is_alerted_once(db, monkeypatch):
    rows = await _rows(db)
    async with db() as s:
        inv = await s.get(Invoice, rows[1].id)
        inv.delivery_claimed_at = NOW - 10_000  # ادعای قدیمی، تمام‌نشده
        await s.commit()

    sent = []

    async def send(bot, user_id, product, **_kw):
        sent.append(user_id)

    monkeypatch.setattr(worker, "_send_product", send)
    bot, messages = _bot()
    await worker.deliver_paid(bot, now=NOW)
    await worker.deliver_paid(bot, now=NOW + 1)

    stuck = await _rows(db)
    assert stuck[1].delivered_at is None
    assert stuck[1].delivery_attempts == worker.MAX_DELIVERY_ATTEMPTS
    assert "نامشخص" in stuck[1].delivery_error
    assert len(sent) == 2  # فقط فاکتورهای سالم فرستاده شدند؛ فاکتور نامشخص نه
    alerts = [m for m in messages if m[0] == OWNER and "نامشخص" in m[1]]
    assert len(alerts) == 1  # یک‌بار هشدار


@pytest.mark.asyncio
async def test_failure_releases_claim_and_retries_later(db, monkeypatch):
    state = {"fail": True}

    async def send(bot, user_id, product, **_kw):
        if state["fail"]:
            raise RuntimeError("network down")

    monkeypatch.setattr(worker, "_send_product", send)
    bot, _ = _bot()
    assert await worker.deliver_paid(bot, now=NOW) == 0
    row = (await _rows(db))[0]
    assert row.delivery_claimed_at is None and row.delivered_at is None and row.delivery_attempts == 1

    state["fail"] = False
    assert await worker.deliver_paid(bot, now=NOW + 5) == 3
