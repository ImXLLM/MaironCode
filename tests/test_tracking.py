"""کد پیگیری و گزارش مشکل پرداخت: تشخیص فقط‌خواندنی، کد یکتا، و دسترسی /track و /resolve."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from handlers import issues
from payments import diagnose as diag_mod
from payments.models import Invoice, PaymentIssue
from payments.networks import Network, Token
from payments.service import create_invoice
from payments.usdt import TRANSFER_TOPIC0

OWNER = 555050
BUYER = 777050
OTHER = 777051
DEP = "0x" + "AB" * 20
TOKEN = Token(symbol="USDT", address="0x55d398326f99059fF775485246999027B3197955", decimals=18)
NET = Network(key="bsc", chain_id=56, rpc_url="x", deposit_address=DEP, confirmations=15, tokens=(TOKEN,))
NOW = int(time.time())
TX = "0x" + "cd" * 32
EXPECTED = 1_000_000 - 1234  # 0.998766 USDT


def _pad(addr):
    return "0x" + addr.lower()[2:].rjust(64, "0")


def _transfer(to, raw, token_addr=TOKEN.address):
    return {"address": token_addr, "topics": [TRANSFER_TOPIC0, _pad("0x" + "11" * 20), _pad(to)],
            "data": "0x" + format(raw, "x").rjust(64, "0"), "logIndex": "0x0"}


def _raw_for(micro):
    return micro * 10 ** 12  # 18 decimals


class FakeRpc:
    def __init__(self, receipt, ts=None):
        self.receipt = receipt
        self.ts = ts if ts is not None else NOW

    async def get_receipt(self, tx):
        return self.receipt

    async def get_block_timestamp(self, n):
        return self.ts


def _inv(**kw):
    base = {"id": 1, "user_id": BUYER, "network": "bsc", "token": "USDT", "deposit_address": DEP,
            "expected_micro": EXPECTED, "created_at": NOW - 100, "expires_at": NOW + 1800, "status": "PENDING"}
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tr.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_not_found_when_no_receipt():
    d = await diag_mod.diagnose(FakeRpc(None), NET, TX, _inv())
    assert d.reason == "not_found" and "شبکه" in d.detail


@pytest.mark.asyncio
async def test_failed_onchain():
    d = await diag_mod.diagnose(FakeRpc({"status": "0x0", "logs": []}), NET, TX, _inv())
    assert d.reason == "failed_onchain"


@pytest.mark.asyncio
async def test_wrong_recipient_when_no_transfer_to_deposit():
    rec = {"status": "0x1", "blockNumber": "0x64", "logs": [_transfer("0x" + "99" * 20, _raw_for(EXPECTED))]}
    d = await diag_mod.diagnose(FakeRpc(rec), NET, TX, _inv())
    assert d.reason == "wrong_recipient" and "USDT" in d.detail


@pytest.mark.asyncio
async def test_wrong_amount_reports_both_amounts():
    rec = {"status": "0x1", "blockNumber": "0x64", "logs": [_transfer(DEP, _raw_for(2_000_000))]}
    d = await diag_mod.diagnose(FakeRpc(rec), NET, TX, _inv())
    assert d.reason == "wrong_amount"
    assert "2.000000" in d.detail and "0.998766" in d.detail


@pytest.mark.asyncio
async def test_wrong_token_contract_is_not_counted():
    rec = {"status": "0x1", "blockNumber": "0x64",
           "logs": [_transfer(DEP, _raw_for(EXPECTED), token_addr="0x" + "77" * 20)]}
    d = await diag_mod.diagnose(FakeRpc(rec), NET, TX, _inv())
    assert d.reason == "wrong_recipient"


@pytest.mark.asyncio
async def test_outside_window():
    rec = {"status": "0x1", "blockNumber": "0x64", "logs": [_transfer(DEP, _raw_for(EXPECTED))]}
    d = await diag_mod.diagnose(FakeRpc(rec, ts=NOW + 10_000), NET, TX, _inv())
    assert d.reason == "outside_window"


@pytest.mark.asyncio
async def test_amount_ok_reports_invoice_status(db):
    async with db() as s:
        inv = Invoice(user_id=BUYER, network="bsc", token="USDT", deposit_address=DEP,
                      expected_micro=EXPECTED, status="PENDING", created_at=NOW, expires_at=NOW + 1800,
                      tracking_code="PGTEST0001")
        s.add(inv)
        await s.commit()
        inv_id = inv.id
    rec = {"status": "0x1", "blockNumber": "0x64", "logs": [_transfer(DEP, _raw_for(EXPECTED))]}
    d = await diag_mod.diagnose(FakeRpc(rec), NET, TX, _inv(id=inv_id, created_at=NOW, expires_at=NOW + 1800))
    assert d.reason == "amount_ok" and "PENDING" in d.detail


@pytest.mark.asyncio
async def test_tracking_codes_are_unique_and_formatted(db):
    a = await create_invoice(BUYER, 1_000_000, NET, TOKEN, now=NOW, rand=lambda: 1)
    b = await create_invoice(BUYER, 2_000_000, NET, TOKEN, now=NOW, rand=lambda: 2)
    assert a.tracking_code and b.tracking_code and a.tracking_code != b.tracking_code
    assert a.tracking_code.startswith("PG") and len(a.tracking_code) == 10


def _cmd(args):
    return CommandObject(prefix="/", command="track", args=args)


def _msg(user_id, text=None):
    m = MagicMock()
    m.from_user.id = user_id
    m.answer = AsyncMock()
    m.bot = MagicMock(send_message=AsyncMock())
    return m


@pytest.fixture
async def one_issue(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    async with db() as s:
        s.add(PaymentIssue(tracking_code="PGABCDEF12", user_id=BUYER, invoice_id=1, tx_hash=TX,
                           reason="wrong_amount", detail="مبلغ اشتباه", status="OPEN", created_at=NOW))
        await s.commit()
    return db


@pytest.mark.asyncio
async def test_track_buyer_sees_own_issue_only(one_issue):
    mine = _msg(BUYER)
    await issues.cmd_track(mine, _cmd("pgabcdef12"))  # کد بزرگ و کوچک فرقی ندارد
    assert "در حال بررسی" in mine.answer.await_args.args[0]
    theirs = _msg(OTHER)
    await issues.cmd_track(theirs, _cmd("PGABCDEF12"))
    assert "پیدا نشد" in theirs.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_owner_can_track_any_and_resolve(one_issue):
    owner = _msg(OWNER)
    await issues.cmd_track(owner, _cmd("PGABCDEF12"))
    assert "مبلغ اشتباه" in owner.answer.await_args.args[0]

    intruder = _msg(BUYER)
    await issues.cmd_resolve(intruder, _cmd("PGABCDEF12"), bot=MagicMock(send_message=AsyncMock()))
    intruder.answer.assert_not_awaited()  # بی‌صدا رد می‌شود

    bot = MagicMock(send_message=AsyncMock())
    await issues.cmd_resolve(_msg(OWNER), _cmd("PGABCDEF12"), bot=bot)
    assert bot.send_message.await_args.args[0] == BUYER
    async with one_issue() as s:
        row = (await s.execute(select(PaymentIssue))).scalars().one()
        assert row.status == "RESOLVED"
