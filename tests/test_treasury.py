"""موجودی خزانه: فقط خواندن، با eth_call و balanceOf."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from handlers import keyboards as kb
from handlers import panel
from payments import treasury
from payments.networks import Network, Token
from payments.rpc import RpcUnavailable

DEP = "0x" + "AB" * 20
TOKEN = Token(symbol="USDT", address="0x55d398326f99059fF775485246999027B3197955", decimals=18)
NET = Network(key="bsc", chain_id=56, rpc_url="x", deposit_address=DEP, confirmations=15, tokens=(TOKEN,))
OWNER = 555040


def test_calldata_is_balanceof_with_padded_address():
    data = treasury.balance_of_calldata(DEP)
    assert data.startswith("0x70a08231")
    assert len(data) == 2 + 8 + 64
    assert data.endswith("ab" * 20)  # آدرس با صفرهای padding، با حروف کوچک


def test_floor_conversion_for_18_decimals():
    raw = 12_345_678_901_234_567_890  # 12.345678901234567890 USDT
    assert treasury.raw_to_floor_micro(raw, 18) == 12_345_678


class FakeRpc:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    async def eth_call(self, to, data):
        if self.error:
            raise self.error
        return self.result

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_read_balances_parses_result():
    rpc = FakeRpc(result="0x" + format(12_345_678_901_234_567_890, "x").rjust(64, "0"))
    out = await treasury.read_balances({"bsc": NET}, rpc_factory=lambda urls: rpc)
    assert len(out) == 1 and out[0].micro == 12_345_678 and out[0].error is None


@pytest.mark.asyncio
async def test_empty_result_means_zero():
    out = await treasury.read_balances({"bsc": NET}, rpc_factory=lambda urls: FakeRpc(result="0x"))
    assert out[0].micro == 0


@pytest.mark.asyncio
async def test_unavailable_rpc_is_reported_not_raised():
    rpc = FakeRpc(error=RpcUnavailable("down"))
    out = await treasury.read_balances({"bsc": NET}, rpc_factory=lambda urls: rpc)
    assert out[0].micro is None and "در دسترس نیست" in out[0].error


def test_module_cannot_send_or_sign_transactions():
    src = Path(treasury.__file__).read_text(encoding="utf-8")
    for forbidden in ("sendRawTransaction", "eth_sendTransaction", "sign_transaction", "private_key", "transfer("):
        assert forbidden not in src


@pytest.mark.asyncio
async def test_treasury_button_is_owner_only(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    m = MagicMock()
    m.text = kb.BTN_TREASURY
    m.from_user.id = 1
    m.answer = AsyncMock()
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    st = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))
    await panel.show_treasury(m, st)
    assert "فقط برای مالک" in m.answer.await_args.args[0]


def test_treasury_button_hidden_from_buyers(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    buyer = [b.text for r in kb.main_menu_keyboard(1).keyboard for b in r]
    assert kb.BTN_TREASURY not in buyer
    assert kb.BTN_TREASURY in [b.text for r in kb.panel_keyboard().keyboard for b in r]
