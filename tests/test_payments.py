"""تست‌های پرداخت USDT (BSC، ۱۸ رقم اعشار): منطق خالص + جریان کامل با RPC جعلی."""
from itertools import count

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import init_db
from payments import service
from payments.models import ConsumedTransfer, Invoice, ScanState
from payments.networks import Network, Token
from payments.usdt import (
    JITTER_MAX,
    JITTER_MIN,
    PaymentError,
    TRANSFER_TOPIC0,
    decode_transfer_log,
    format_micro,
    is_settled,
    jitter_from_random,
    raw_to_micro,
    usdt_to_micro,
)

DEPOSIT = "0x" + "ab" * 20
TOKEN_ADDR = "0x55d398326f99059fF775485246999027B3197955"
SENDER = "0x" + "11" * 20
USDT18 = Token(symbol="USDT", address=TOKEN_ADDR, decimals=18)
BSC = Network(key="bsc", chain_id=56, rpc_url="unused", deposit_address=DEPOSIT,
              confirmations=3, tokens=(USDT18,))


def raw(micro: int) -> int:
    """میکرو-USDT → مقدار خام ۱۸ رقمی، همان چیزی که روی BSC می‌آید."""
    return micro * 10**12


# ---------- منطق خالص ----------

def test_usdt_to_micro_exact():
    assert usdt_to_micro("35") == 35_000_000
    assert usdt_to_micro("12.5") == 12_500_000


@pytest.mark.parametrize("bad", ["abc", "-1", "0", "1.0000001", "nan", ""])
def test_usdt_to_micro_rejects(bad):
    with pytest.raises(PaymentError):
        usdt_to_micro(bad)


def test_raw_to_micro_18_decimals():
    assert raw_to_micro(raw(35_010_000), 18) == 35_010_000
    assert raw_to_micro(raw(35_010_000) + 1, 18) is None   # باقیمانده → تطبیق نمی‌شود
    assert raw_to_micro(35_000_000, 6) == 35_000_000


def test_format_micro():
    assert format_micro(35_010_000) == "35.010000"


def test_jitter_always_in_window():
    for r in [0, 1, 2**32 - 1, 123456789, JITTER_MAX]:
        assert JITTER_MIN <= jitter_from_random(r) <= JITTER_MAX


def test_decode_transfer_log_roundtrip():
    topics = [TRANSFER_TOPIC0, "0x" + "0" * 24 + SENDER[2:], "0x" + "0" * 24 + DEPOSIT[2:]]
    to_addr, amount = decode_transfer_log(topics, "0x" + format(raw(35_010_000), "064x"))
    assert to_addr == DEPOSIT and amount == raw(35_010_000)


def test_decode_rejects_non_transfer():
    with pytest.raises(PaymentError):
        decode_transfer_log(["0x" + "00" * 32, "0x", "0x"], "0x" + "00" * 32)


def test_settlement_needs_exact_amount_and_depth():
    assert is_settled(100, 100, confirmations=3, depth=3)
    assert not is_settled(100, 100, confirmations=2, depth=3)
    assert not is_settled(100, 99, confirmations=10, depth=3)


# ---------- جریان کامل با دیتابیس موقت ----------

class FakeRpc:
    def __init__(self, tip: int, chain_id: int = 56):
        self.tip = tip
        self._chain_id = chain_id
        self.logs: list[dict] = []

    async def chain_id(self) -> int:
        return self._chain_id

    async def block_number(self) -> int:
        return self.tip

    async def get_transfer_logs(self, lo, hi, token, to_address):
        return [l for l in self.logs if lo <= int(l["blockNumber"], 16) <= hi]


def make_log(amount_raw: int, block: int, tx: str, idx: int = 0) -> dict:
    return {
        "transactionHash": tx,
        "logIndex": hex(idx),
        "blockNumber": hex(block),
        "topics": [TRANSFER_TOPIC0, "0x" + "0" * 24 + SENDER[2:], "0x" + "0" * 24 + DEPOSIT[2:]],
        "data": "0x" + format(amount_raw, "064x"),
    }


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pay.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await init_db()
    yield factory
    await engine.dispose()


async def test_full_flow_detect_then_settle(db):
    rpc = FakeRpc(tip=100)
    inv = await service.create_invoice(1, 35_000_000, BSC, USDT18, now=1000, rand=lambda: 0)
    assert inv.expected_micro == 35_000_000 + JITTER_MIN
    assert inv.network == "bsc" and inv.token == "USDT"

    rpc.logs = [make_log(raw(inv.expected_micro), block=99, tx="0xaa")]
    r = await service.scan_once(BSC, rpc, now=1000)
    assert r["paid"] == []                       # 100-99+1 = 2 < 3
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "DETECTED"

    rpc.tip = 101                                # 3 تأیید
    r = await service.scan_once(BSC, rpc, now=1000)
    assert r["paid"] == [inv.id]
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        assert row.status == "PAID" and row.tx_hash == "0xaa"


async def test_replayed_log_is_consumed_once(db):
    rpc = FakeRpc(tip=100)
    inv = await service.create_invoice(1, 10_000_000, BSC, USDT18, now=1000, rand=lambda: 0)
    rpc.logs = [make_log(raw(inv.expected_micro), block=98, tx="0xbb")]
    await service.scan_once(BSC, rpc, now=1000)
    await service.scan_once(BSC, rpc, now=1000)
    async with db() as s:
        assert len((await s.execute(select(ConsumedTransfer))).scalars().all()) == 1


async def test_underpayment_is_not_matched(db):
    rpc = FakeRpc(tip=100)
    inv = await service.create_invoice(1, 10_000_000, BSC, USDT18, now=1000, rand=lambda: 0)
    rpc.logs = [make_log(raw(inv.expected_micro - 1), block=98, tx="0xcc")]
    await service.scan_once(BSC, rpc, now=1000)
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "PENDING"
        rows = (await s.execute(select(ConsumedTransfer))).scalars().all()
        assert rows[0].invoice_id is None


async def test_dust_beyond_6_decimals_is_not_matched(db):
    rpc = FakeRpc(tip=100)
    inv = await service.create_invoice(1, 10_000_000, BSC, USDT18, now=1000, rand=lambda: 0)
    rpc.logs = [make_log(raw(inv.expected_micro) + 1, block=98, tx="0xdd")]
    await service.scan_once(BSC, rpc, now=1000)
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "PENDING"


async def test_expired_invoice_is_not_matched_by_late_payment(db):
    rpc = FakeRpc(tip=100)
    inv = await service.create_invoice(1, 10_000_000, BSC, USDT18, ttl=60, now=1000, rand=lambda: 0)
    await service.scan_once(BSC, rpc, now=2000)
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "EXPIRED"
    rpc.logs = [make_log(raw(inv.expected_micro), block=99, tx="0xee")]
    rpc.tip = 103
    await service.scan_once(BSC, rpc, now=2001)
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "EXPIRED"


async def test_two_open_invoices_get_distinct_amounts(db):
    seq = count(0)
    a = await service.create_invoice(1, 10_000_000, BSC, USDT18, now=1000, rand=lambda: next(seq))
    b = await service.create_invoice(2, 10_000_000, BSC, USDT18, now=1000, rand=lambda: next(seq))
    assert a.expected_micro != b.expected_micro


async def test_wrong_chain_id_refuses_to_scan(db):
    rpc = FakeRpc(tip=100, chain_id=8453)  # RPC اشتباه: Base به‌جای BSC
    with pytest.raises(PaymentError):
        await service.scan_once(BSC, rpc, now=1000)


async def test_same_amount_on_two_networks_does_not_conflict(db):
    base = Network(key="base", chain_id=8453, rpc_url="unused", deposit_address=DEPOSIT,
                   confirmations=3, tokens=(Token("USDC", "0x" + "cc" * 20, 6),))
    a = await service.create_invoice(1, 10_000_000, BSC, USDT18, now=1000, rand=lambda: 0)
    b = await service.create_invoice(2, 10_000_000, base, base.tokens[0], now=1000, rand=lambda: 0)
    assert a.expected_micro == b.expected_micro   # مجاز است: شبکه‌ها جدا هستند


async def test_scan_state_is_kept_per_chain(db):
    rpc = FakeRpc(tip=100)
    await service.scan_once(BSC, rpc, now=1000)
    async with db() as s:
        assert (await s.get(ScanState, 56)).last_block == 99  # tip-1: RPC head safety
    rpc.tip = 105
    r = await service.scan_once(BSC, rpc, now=1000)
    assert r["tip"] == 105
