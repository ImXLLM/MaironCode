"""تست‌های پرداخت USDT (BSC، ۱۸ رقم اعشار): منطق خالص + تأیید با هش تراکنش (RPC جعلی)."""
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import init_db
from payments import service
from payments.models import Invoice
from payments.networks import Network, Token
from payments.usdt import (
    JITTER_MAX,
    JITTER_MIN,
    TRANSFER_TOPIC0,
    PaymentError,
    format_micro,
    is_settled,
    jitter_from_random,
    raw_to_micro,
    usdt_to_micro,
)

DEPOSIT = "0x" + "ab" * 20
TOKEN_ADDR = "0x55d398326f99059fF775485246999027B3197955"
SENDER = "0x" + "11" * 20
OTHER = "0x" + "22" * 20
TX = "0x" + "aa" * 32
USDT18 = Token(symbol="USDT", address=TOKEN_ADDR, decimals=18)
BSC = Network(key="bsc", chain_id=56, rpc_url="unused", deposit_address=DEPOSIT,
              confirmations=3, tokens=(USDT18,))
NETS = {"bsc": BSC}


def raw(micro: int) -> int:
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
    assert raw_to_micro(raw(35_000_000), 18) == 35_000_000
    assert raw_to_micro(raw(35_000_000) + 1, 18) is None
    assert raw_to_micro(35_000_000, 6) == 35_000_000


def test_format_micro():
    assert format_micro(35_000_000) == "35.000000"


def test_jitter_is_small_and_in_window():
    """جیتر کمتر از یک سنت است و همیشه در بازه می‌ماند."""
    assert JITTER_MAX < 10_000
    for r in range(0, 100_000, 997):
        assert JITTER_MIN <= jitter_from_random(r) <= JITTER_MAX


def test_settlement_needs_exact_amount_and_depth():
    assert is_settled(100, 100, confirmations=3, depth=3)
    assert not is_settled(100, 100, confirmations=2, depth=3)
    assert not is_settled(100, 99, confirmations=10, depth=3)


# ---------- جریان با دیتابیس موقت و RPC جعلی ----------

class FakeRpc:
    def __init__(self, tip: int, chain_id: int = 56):
        self.tip = tip
        self._chain_id = chain_id
        self.receipts: dict[str, dict] = {}
        self.timestamps: dict[int, int] = {}

    async def chain_id(self):
        return self._chain_id

    async def block_number(self):
        return self.tip

    async def get_receipt(self, tx):
        return self.receipts.get(tx)

    async def get_block_timestamp(self, number):
        return self.timestamps.get(number, 1_000)

    async def aclose(self):
        pass


def transfer_log(amount_raw: int, idx: int = 0, to: str = DEPOSIT, token: str = TOKEN_ADDR) -> dict:
    return {
        "address": token,
        "logIndex": hex(idx),
        "topics": [TRANSFER_TOPIC0, "0x" + "0" * 24 + SENDER[2:], "0x" + "0" * 24 + to[2:]],
        "data": "0x" + format(amount_raw, "064x"),
    }


def receipt(block: int, logs: list[dict], status: str = "0x1") -> dict:
    return {"status": status, "blockNumber": hex(block), "logs": logs}


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pay.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await init_db()
    yield factory
    await engine.dispose()


async def _invoice(user_id=42, base=35_000_000, now=1000, ttl=1800, rand=None):
    kwargs = {} if rand is None else {"rand": rand}
    return await service.create_invoice(user_id=user_id, base_micro=base, net=BSC, token=USDT18,
                                        now=now, ttl=ttl, **kwargs)


async def _verify(inv, rpc, tx=TX, user_id=42):
    return await service.verify_tx_hash(user_id, inv.id, tx, NETS, rpc_factory=lambda url: rpc, now=1000)


async def _status(inv_id):
    async with database.async_session() as s:
        return await s.get(Invoice, inv_id)


async def test_invoice_amount_is_slightly_below_price(db):
    inv = await _invoice()
    assert 35_000_000 - JITTER_MAX <= inv.expected_micro < 35_000_000


async def test_valid_hash_detects_then_settles(db):
    inv = await _invoice()
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro))])
    rpc.timestamps[99] = 1010

    out = await _verify(inv, rpc)
    assert out.state == "detected"
    row = await _status(inv.id)
    assert row.status == "DETECTED" and row.tx_hash == TX and row.block_number == 99

    report = await service.settle_tick(BSC, rpc)           # tip 100: 2 تأیید < 3
    assert report["paid"] == []
    rpc.tip = 101                                           # 3 تأیید
    report = await service.settle_tick(BSC, rpc)
    assert report["paid"] == [inv.id]
    assert (await _status(inv.id)).status == "PAID"


async def test_underpaid_amount_goes_to_manual_review(db):
    """مبلغ کمتر از فاکتور (حتی ۱ میکرو) رد کورکورانه نمی‌شود؛ UNDERPAID ثبت می‌شود تا مالک دستی بررسی کند."""
    inv = await _invoice()
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro - 1))])
    out = await _verify(inv, rpc)
    assert out.state == "underpaid"
    assert (await _status(inv.id)).status == "UNDERPAID"


async def test_overpaid_amount_is_rejected_with_clear_message(db):
    inv = await _invoice()
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro + 1_000_000))])
    with pytest.raises(PaymentError, match="دقیقاً"):
        await _verify(inv, rpc)
    assert (await _status(inv.id)).status == "PENDING"


async def test_wrong_recipient_is_rejected(db):
    inv = await _invoice()
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro), to=OTHER)])
    with pytest.raises(PaymentError, match="ندارد"):
        await _verify(inv, rpc)


async def test_wrong_token_contract_is_rejected(db):
    inv = await _invoice()
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro), token="0x" + "33" * 20)])
    with pytest.raises(PaymentError, match="ندارد"):
        await _verify(inv, rpc)


async def test_reverted_tx_is_rejected(db):
    inv = await _invoice()
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro))], status="0x0")
    with pytest.raises(PaymentError, match="ناموفق"):
        await _verify(inv, rpc)


async def test_unknown_tx_is_pending_not_error(db):
    inv = await _invoice()
    out = await _verify(inv, FakeRpc(tip=100))
    assert out.state == "pending"
    assert (await _status(inv.id)).status == "PENDING"


async def test_same_tx_cannot_pay_two_invoices(db):
    first = await _invoice(rand=lambda: 0)
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(first.expected_micro))])
    assert (await _verify(first, rpc)).state == "detected"
    # صورتحساب دوم وقتی اولی دیگر PENDING نیست، همان مبلغ را می‌گیرد
    second = await _invoice(rand=lambda: 0)
    assert second.expected_micro == first.expected_micro
    with pytest.raises(PaymentError, match="قبلاً"):
        await _verify(second, rpc)


async def test_tx_before_invoice_creation_is_rejected(db):
    inv = await _invoice(now=1000)
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro))])
    rpc.timestamps[99] = 100                    # خیلی قبل از ساخت صورتحساب
    with pytest.raises(PaymentError, match="زمان"):
        await _verify(inv, rpc)


async def test_bad_hash_format_is_rejected(db):
    inv = await _invoice()
    with pytest.raises(PaymentError, match="هش نامعتبر"):
        await service.verify_tx_hash(42, inv.id, "0x123", NETS, rpc_factory=lambda u: FakeRpc(100))


async def test_other_users_invoice_is_rejected(db):
    inv = await _invoice(user_id=42)
    with pytest.raises(PaymentError, match="مال شما"):
        await _verify(inv, FakeRpc(100), user_id=7)


async def test_chain_mismatch_stops_verification(db):
    inv = await _invoice()
    with pytest.raises(PaymentError, match="chainId"):
        await _verify(inv, FakeRpc(tip=100, chain_id=1))


async def test_expired_invoice_accepts_hash_paid_inside_window(db):
    inv = await _invoice(now=1000, ttl=60)     # انقضا در 1060
    await service.settle_tick(BSC, FakeRpc(tip=100), now=2000)
    assert (await _status(inv.id)).status == "EXPIRED"
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro))])
    rpc.timestamps[99] = 1010                  # داخل مهلت پرداخت شده
    assert (await _verify(inv, rpc)).state == "detected"


async def test_tx_after_expiry_is_rejected(db):
    inv = await _invoice(now=1000, ttl=60)
    await service.settle_tick(BSC, FakeRpc(tip=100), now=2000)
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = receipt(99, [transfer_log(raw(inv.expected_micro))])
    rpc.timestamps[99] = 5000                  # بعد از مهلت
    with pytest.raises(PaymentError, match="زمان"):
        await _verify(inv, rpc)
