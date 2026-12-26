"""کیفیت مسیر پول: هشدار به مالک برای تحویل ناموفق، و هدایت کامل تحویل."""
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import Product
from payments import worker
from payments.models import Invoice

OWNER = 555002
BUYER = 777002


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'q.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


@pytest.fixture
async def paid_invoice(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    fake_file = tmp_path / "p.zip"
    fake_file.write_bytes(b"zip")
    now = int(time.time())
    async with db() as s:
        p = Product(name="دژبان", description="", price=1, currency="USDT", stock=0, active=True,
                    product_type="digital", price_usdt_micro=1_000_000,
                    file_path=str(fake_file), file_size=3)
        s.add(p)
        await s.flush()
        s.add(Invoice(user_id=BUYER, product_id=p.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=999_000, status="PAID",
                      created_at=now, expires_at=now + 60))
        await s.commit()
    return db


@pytest.mark.asyncio
async def test_owner_alerted_once_when_delivery_gives_up(paid_invoice):
    bot = MagicMock()
    bot.send_document = AsyncMock(side_effect=RuntimeError("telegram down"))
    bot.send_message = AsyncMock()

    for i in range(worker.MAX_DELIVERY_ATTEMPTS + 3):
        await worker.deliver_paid(bot, now=1000 + i)

    owner_alerts = [c for c in bot.send_message.await_args_list if c.args and c.args[0] == OWNER]
    assert len(owner_alerts) == 1, "هشدار باید فقط یک بار برسد"
    text = owner_alerts[0].args[1]
    assert str(BUYER) in text and "پرداخت انجام شده" in text

    async with paid_invoice() as s:
        inv = (await s.execute(select(Invoice))).scalars().one()
    assert inv.delivery_attempts == worker.MAX_DELIVERY_ATTEMPTS
    assert inv.delivered_at is None


@pytest.mark.asyncio
async def test_no_alert_while_retries_remain(paid_invoice):
    bot = MagicMock()
    bot.send_document = AsyncMock(side_effect=RuntimeError("temporary"))
    bot.send_message = AsyncMock()
    await worker.deliver_paid(bot, now=1000)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_delivery_marks_invoice(paid_invoice):
    bot = MagicMock()
    bot.send_document = AsyncMock()
    assert await worker.deliver_paid(bot, now=2000) == 1
    bot.send_document.assert_awaited_once()
    assert await worker.deliver_paid(bot, now=2001) == 0


@pytest.mark.asyncio
async def test_settle_refuses_when_tx_left_the_chain(db, monkeypatch):
    """اگر تراکنش بعد از DETECTED از زنجیره حذف یا در بلاک دیگری ثبت شده باشد، فاکتور PAID نمی‌شود."""
    from payments import service
    from payments.networks import Network

    now = int(time.time())
    async with db() as s:
        s.add(Invoice(user_id=BUYER, product_id=None, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=999_000, status="DETECTED",
                      created_at=now, expires_at=now + 60, tx_hash="0x" + "ab" * 32, block_number=100))
        await s.commit()

    net = Network(key="bsc", chain_id=56, rpc_url="x", deposit_address="0x" + "1" * 40,
                  confirmations=3, tokens=[])

    class Rpc:
        def __init__(self, receipt):
            self.receipt = receipt

        async def get_receipt(self, tx):
            return self.receipt

    # رسید در بلاک دیگری → نباید settle شود
    assert await service._settle(200, net, Rpc({"status": "0x1", "blockNumber": "0x65"})) == []
    # رسید ناپدید شده → نباید settle شود
    assert await service._settle(200, net, Rpc(None)) == []
    # رسید درست در بلاک اصلی → باید PAID شود
    assert len(await service._settle(200, net, Rpc({"status": "0x1", "blockNumber": "0x64"}))) == 1
