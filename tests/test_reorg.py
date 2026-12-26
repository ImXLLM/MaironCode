"""برگشت reorg: شمارش خطا، برگشت اتمیک، توقف با سر زنجیره‌ی عقب‌رفته، و هشدار مالک."""
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from payments import service, worker
from payments.models import ConsumedTransfer, Invoice, ScanState
from payments.networks import Network
from payments.service import PaymentError

BUYER = 777020
TX = "0x" + "cd" * 32
DEP = "0x" + "1" * 40
NET = Network(key="bsc", chain_id=56, rpc_url="x", deposit_address=DEP, confirmations=15, tokens=())


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


class MissingRpc:
    """RPC که رسید تراکنش را ندارد (تراکنش از زنجیره رفته)."""

    async def get_receipt(self, tx):
        return None


class OnChainRpc:
    async def get_receipt(self, tx):
        return {"status": "0x1", "blockNumber": "0x64"}  # بلاک 100، همان بلاک ثبت‌شده


async def _seed_detected(factory, *, expires_in=3600, strikes=0):
    now = int(time.time())
    async with factory() as s:
        inv = Invoice(user_id=BUYER, product_id=None, network="bsc", token="USDT", deposit_address=DEP,
                      expected_micro=1_000_000 + 5, status="DETECTED", created_at=now,
                      expires_at=now + expires_in, tx_hash=TX, block_number=100, reorg_strikes=strikes)
        s.add(inv)
        await s.flush()
        s.add(ConsumedTransfer(chain_id=56, tx_hash=TX, log_index=0, token="USDT", to_address=DEP,
                               amount_raw="1000005", block_number=100, invoice_id=inv.id))
        await s.commit()
        return inv.id


async def _inv(factory, inv_id):
    async with factory() as s:
        return await s.get(Invoice, inv_id)


async def _consumed(factory):
    async with factory() as s:
        return len((await s.execute(select(ConsumedTransfer))).scalars().all())


@pytest.mark.asyncio
async def test_reorg_reverts_only_after_three_strikes(db):
    inv_id = await _seed_detected(db)
    reverted = []
    for expected_strikes in (1, 2):
        await service._settle(200, NET, MissingRpc(), now=int(time.time()), reverted=reverted)
        inv = await _inv(db, inv_id)
        assert inv.status == "DETECTED" and inv.reorg_strikes == expected_strikes
    assert reverted == []

    await service._settle(200, NET, MissingRpc(), now=int(time.time()), reverted=reverted)
    inv = await _inv(db, inv_id)
    assert reverted == [inv_id]
    assert inv.status == "PENDING" and inv.tx_hash is None and inv.block_number is None
    assert inv.reorg_strikes == 0
    assert await _consumed(db) == 0  # تراکنش آزاد شد


@pytest.mark.asyncio
async def test_revert_after_deadline_goes_to_expired(db):
    inv_id = await _seed_detected(db, expires_in=-10, strikes=2)
    reverted = []
    await service._settle(200, NET, MissingRpc(), now=int(time.time()), reverted=reverted)
    assert reverted == [inv_id]
    assert (await _inv(db, inv_id)).status == "EXPIRED"


@pytest.mark.asyncio
async def test_strikes_reset_when_tx_is_back(db):
    inv_id = await _seed_detected(db, strikes=2)
    paid = await service._settle(105, NET, OnChainRpc(), now=int(time.time()))  # 105-100+1=6 < 15
    assert paid == []  # هنوز تأیید کافی نیست؛ مهم این است که شمارنده صفر شده
    assert (await _inv(db, inv_id)).reorg_strikes == 0


@pytest.mark.asyncio
async def test_settles_when_confirmed_and_on_chain(db):
    inv_id = await _seed_detected(db)
    paid = await service._settle(200, NET, OnChainRpc(), now=int(time.time()))  # 200-100+1=101 ≥ 15
    assert paid == [inv_id]
    assert (await _inv(db, inv_id)).status == "PAID"


@pytest.mark.asyncio
async def test_tip_going_backwards_halts_the_scan(db):
    async with db() as s:
        s.add(ScanState(chain_id=56, last_block=1000))
        await s.commit()
    rpc = MagicMock(chain_id=AsyncMock(return_value=56), block_number=AsyncMock(return_value=900))
    with pytest.raises(PaymentError):
        await service.settle_tick(NET, rpc, now=int(time.time()))


@pytest.mark.asyncio
async def test_small_tip_lag_is_tolerated_and_state_advances(db):
    async with db() as s:
        s.add(ScanState(chain_id=56, last_block=1000))
        await s.commit()
    rpc = MagicMock(chain_id=AsyncMock(return_value=56), block_number=AsyncMock(return_value=960))
    result = await service.settle_tick(NET, rpc, now=int(time.time()))  # عقب‌ماندگی ۴۰ بلاک مجاز است
    assert result["tip"] == 960
    async with db() as s:
        assert (await s.get(ScanState, 56)).last_block == 1000  # بالا نمی‌رود، پایین نمی‌آید


@pytest.mark.asyncio
async def test_owner_is_alerted_about_reverted_invoices(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "555030")
    bot = MagicMock(send_message=AsyncMock())
    await worker._alert_owner_reverted(bot, "bsc", [7, 8])
    args = bot.send_message.await_args.args
    assert args[0] == 555030 and "#7" in args[1] and "#8" in args[1]
