from zoneinfo import ZoneInfo

"""تایم‌لاین صورتحساب: هر تغییر وضعیت یک رویداد ثبت می‌کند و /track آن را به زمان محلی نشان می‌دهد."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import timeutil
from database import Product
from handlers import issues
from payments import service, worker
from payments.models import Invoice, InvoiceEvent
from payments.networks import Network, Token
from payments.timeline import render_timeline
from payments.usdt import TRANSFER_TOPIC0

BUYER = 777300
OTHER = 777301
OWNER = 555300
DEP = "0x" + "ab" * 20
TOKEN = Token(symbol="USDT", address="0x55d398326f99059fF775485246999027B3197955", decimals=18)
NET = Network(key="bsc", chain_id=56, rpc_url="x", deposit_address=DEP, confirmations=3, tokens=(TOKEN,))
NETS = {"bsc": NET}
TX = "0x" + "cd" * 32
T0 = 1_000_000


def _pad(addr):
    return "0x" + addr.lower()[2:].rjust(64, "0")


class FakeRpc:
    def __init__(self):
        self.tip = 100
        self.receipts: dict[str, dict] = {}

    async def chain_id(self):
        return 56

    async def block_number(self):
        return self.tip

    async def get_receipt(self, tx):
        return self.receipts.get(tx)

    async def get_block_timestamp(self, n):
        return T0

    async def aclose(self):
        pass


def _receipt_for(amount_micro: int, block: int = 99):
    raw = amount_micro * 10 ** 12
    log = {"address": TOKEN.address, "logIndex": "0x0",
           "topics": [TRANSFER_TOPIC0, _pad("0x" + "11" * 20), _pad(DEP)],
           "data": "0x" + format(raw, "064x")}
    return {"status": "0x1", "blockNumber": hex(block), "logs": [log]}


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tl.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


async def _kinds(factory, inv_id):
    async with factory() as s:
        rows = (await s.execute(select(InvoiceEvent).where(InvoiceEvent.invoice_id == inv_id)
                                .order_by(InvoiceEvent.id))).scalars().all()
    return [r.kind for r in rows]


async def test_full_life_is_recorded_in_order(db, monkeypatch):
    monkeypatch.setattr(worker, "_send_product", AsyncMock())
    async with db() as s:
        s.add(Product(id=1, name="A", price=1, price_usdt_micro=1_000_000, product_type="digital", active=True))
        await s.commit()
    inv = await service.create_invoice(BUYER, 1_000_000, NET, TOKEN, product_id=1, now=T0)
    rpc = FakeRpc()
    rpc.receipts[TX] = _receipt_for(inv.expected_micro)

    out = await service.verify_tx_hash(BUYER, inv.id, TX, NETS, rpc_factory=lambda url: rpc, now=T0)
    assert out.state == "detected"
    await service.settle_tick(NET, rpc, now=T0)              # 2 تأیید < 3
    rpc.tip = 103
    await service.settle_tick(NET, rpc, now=T0)              # 5 تأیید: PAID
    assert await worker.deliver_paid(MagicMock(), now=T0 + 5) == 1

    assert await _kinds(db, inv.id) == ["CREATED", "DETECTED", "PAID", "DELIVERED"]
    async with db() as s:
        row = await s.get(Invoice, inv.id)
    assert row.paid_at is not None and row.delivered_at == T0 + 5


async def test_revert_and_expiry_are_recorded(db):
    async with db() as s:
        s.add(Product(id=2, name="B", price=1, price_usdt_micro=1_000_000, product_type="digital", active=True))
        await s.commit()
    inv = await service.create_invoice(BUYER, 1_000_000, NET, TOKEN, product_id=2, now=T0, ttl=60)
    rpc = FakeRpc()
    rpc.receipts[TX] = _receipt_for(inv.expected_micro)
    await service.verify_tx_hash(BUYER, inv.id, TX, NETS, rpc_factory=lambda url: rpc, now=T0)
    rpc.receipts.clear()                                     # تراکنش از زنجیره رفته
    for _ in range(3):
        await service.settle_tick(NET, rpc, now=T0)
    assert "REVERTED" in await _kinds(db, inv.id)

    late = await service.create_invoice(OTHER, 1_000_000, NET, TOKEN, product_id=2, now=T0, ttl=60)
    await service.settle_tick(NET, rpc, now=T0 + 3600)
    assert "EXPIRED" in await _kinds(db, late.id)


async def test_delivery_failure_is_recorded_each_attempt(db, monkeypatch):
    async with db() as s:
        s.add(Product(id=3, name="C", price=1, price_usdt_micro=1_000_000, product_type="digital", active=True))
        await s.commit()
    inv = await service.create_invoice(BUYER, 1_000_000, NET, TOKEN, product_id=3, now=T0)
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        row.status = "PAID"
        await s.commit()
    monkeypatch.setattr(worker, "_send_product", AsyncMock(side_effect=RuntimeError("تلگرام قطع است")))
    await worker.deliver_paid(MagicMock(), now=T0 + 1)
    assert await _kinds(db, inv.id) == ["CREATED", "DELIVERY_FAILED"]


def _msg(user_id, text=""):
    m = MagicMock()
    m.from_user = SimpleNamespace(id=user_id)
    m.answer = AsyncMock()
    return m


async def _seed_invoice(db, user=BUYER):
    async with db() as s:
        s.add(Product(id=9, name="Z", price=1, price_usdt_micro=1_000_000, product_type="digital", active=True))
        await s.commit()
    inv = await service.create_invoice(user, 1_000_000, NET, TOKEN, product_id=9, now=T0)
    return inv


async def test_track_shows_invoice_timeline_to_buyer_only(db, monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", ZoneInfo("Africa/Cairo"))
    inv = await _seed_invoice(db)
    monkeypatch.setattr(issues, "is_owner", lambda uid: uid == OWNER)

    owner_msg = _msg(OWNER)
    await issues.cmd_track(owner_msg, CommandObject(args=inv.tracking_code.lower()))
    text = owner_msg.answer.await_args.args[0]
    assert inv.tracking_code in text and "تایم‌لاین" in text and "صورتحساب ساخته شد" in text

    buyer_msg = _msg(BUYER)
    await issues.cmd_track(buyer_msg, CommandObject(args=inv.tracking_code))
    assert "صورتحساب ساخته شد" in buyer_msg.answer.await_args.args[0]

    other_msg = _msg(OTHER)
    await issues.cmd_track(other_msg, CommandObject(args=inv.tracking_code))
    assert other_msg.answer.await_args.args[0] == "کدی با این مشخصات پیدا نشد."


async def test_timeline_shows_local_clock(db, monkeypatch):
    monkeypatch.setattr(timeutil, "SHOP_TZ", ZoneInfo("Africa/Cairo"))
    async with db() as s:
        s.add(InvoiceEvent(invoice_id=5, at=1800000000, kind="CREATED", detail=""))
        await s.commit()
        events = (await s.execute(select(InvoiceEvent))).scalars().all()
    assert render_timeline(events) == "10:00  صورتحساب ساخته شد"
    assert render_timeline([]) == "هنوز رویدادی ثبت نشده است."


def test_unknown_event_kind_is_rejected():
    from payments.timeline import record_event
    with pytest.raises(ValueError):
        record_event(MagicMock(), 1, "NOPE")


async def test_existing_database_gets_paid_at_column(tmp_path, monkeypatch):
    """دیتابیس قدیمی بدون paid_at: راه‌اندازی دوباره ستون را اضافه می‌کند و داده‌ها را از دست نمی‌دهد."""
    from sqlalchemy import text

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE invoices DROP COLUMN paid_at"))
    await database.init_db()
    async with engine.connect() as conn:
        cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(invoices)"))).fetchall()}
    assert "paid_at" in cols
    await engine.dispose()
