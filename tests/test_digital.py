"""تست‌های فروش دیجیتال: مهاجرت ستون‌ها، ثبت محصول، لینک R2، تحویل، و فرمان خرید."""
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import Product, init_db
from handlers import buy as buy_mod
from payments import storage, worker
from payments.catalog import add_digital_product
from payments.models import Invoice
from payments.networks import Network, Token
from payments.service import create_invoice
from payments.usdt import PaymentError

DEPOSIT = "0x" + "ab" * 20
USDT18 = Token("USDT", "0x55d398326f99059fF775485246999027B3197955", 18)
BSC = Network(key="bsc", chain_id=56, rpc_url="unused", deposit_address=DEPOSIT,
              confirmations=3, tokens=(USDT18,))


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'd.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await init_db()
    yield factory
    await engine.dispose()


def _zip(tmp_path, size=1024, name="product.zip"):
    p = tmp_path / name
    p.write_bytes(b"x" * size)
    return str(p)


# ---------- مهاجرت ستون‌ها ----------

async def test_old_database_gets_new_product_columns(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)  # جدول محصول به شکل قدیمی
    con.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, "
                "description TEXT, price FLOAT NOT NULL, currency VARCHAR(10), stock INTEGER, "
                "category_id INTEGER, active BOOLEAN, created_at DATETIME)")
    con.execute("INSERT INTO products (name, price, currency, stock, active) VALUES ('قدیمی', 5, 'EUR', 3, 1)")
    con.commit()
    con.close()

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", async_sessionmaker(bind=engine, expire_on_commit=False))
    await init_db()
    await init_db()  # دوبار اجرا نباید خطا بدهد
    await engine.dispose()

    con = sqlite3.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(products)")}
    rows = con.execute("SELECT name, product_type FROM products").fetchall()
    con.close()
    assert {"price_usdt_micro", "file_path", "r2_key", "product_type", "version"} <= cols
    assert rows == [("قدیمی", "physical")]  # داده‌ی قدیمی حفظ و پیش‌فرض درست شده


# ---------- ثبت محصول ----------

async def test_add_digital_product_copies_file_and_stores_price(db, tmp_path):
    src = _zip(tmp_path)
    p = await add_digital_product("قالب", "25", src, version="1.0.0",
                                  license_text="شخصی", storage_dir=str(tmp_path / "store"))
    assert p.price_usdt_micro == 25_000_000
    assert p.product_type == "digital"
    assert p.file_size == 1024
    assert (tmp_path / "store").exists()
    assert p.file_path.startswith(str(tmp_path / "store"))


async def test_add_product_rejects_bad_input(db, tmp_path):
    src = _zip(tmp_path)
    with pytest.raises(PaymentError):
        await add_digital_product("x", "0", src, storage_dir=str(tmp_path))
    with pytest.raises(PaymentError):
        await add_digital_product("x", "5", str(tmp_path / "nope.zip"), storage_dir=str(tmp_path))
    with pytest.raises(PaymentError):
        await add_digital_product("", "5", src, storage_dir=str(tmp_path))


async def test_large_file_without_r2_is_refused(db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MAX_TELEGRAM_UPLOAD", 100)  # برای تست، سقف را کوچک می‌کنیم
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    with pytest.raises(PaymentError, match="R2"):
        await add_digital_product("big", "5", _zip(tmp_path, size=500), storage_dir=str(tmp_path))


# ---------- لینک R2 ----------

R2_ENV = {"R2_ACCOUNT_ID": "acc123", "R2_BUCKET": "shop", "R2_ACCESS_KEY_ID": "AKIDTEST",
          "R2_SECRET_ACCESS_KEY": "SECRETTEST"}


def test_presign_expiry_is_capped_at_300(monkeypatch):
    for k, v in R2_ENV.items():
        monkeypatch.setenv(k, v)
    url = storage.presign_get("products/a.zip", expires_in=99999)
    assert "X-Amz-Expires=300" in url
    assert "acc123.r2.cloudflarestorage.com" in url


@pytest.mark.parametrize("bad", ["", "../etc/passwd", "/abs/path", "a/../b"])
def test_presign_rejects_bad_keys(monkeypatch, bad):
    for k, v in R2_ENV.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(storage.StorageError):
        storage.presign_get(bad)


def test_presign_without_config_fails(monkeypatch):
    for k in R2_ENV:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(storage.StorageError):
        storage.presign_get("a.zip")


# ---------- تحویل بعد از PAID ----------

async def _paid_invoice(product_id: int, user_id: int = 42) -> int:
    inv = await create_invoice(user_id, 25_000_000, BSC, USDT18, product_id=product_id,
                               now=1000, rand=lambda: 0)
    async with database.async_session() as s:
        row = await s.get(Invoice, inv.id)
        row.status = "PAID"
        await s.commit()
    return inv.id


async def test_paid_invoice_delivers_file_once(db, tmp_path):
    p = await add_digital_product("قالب", "25", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    inv_id = await _paid_invoice(p.id)
    bot = MagicMock()
    bot.send_document = AsyncMock()

    assert await worker.deliver_paid(bot, now=5000) == 1
    assert await worker.deliver_paid(bot, now=5001) == 0  # دوباره فرستاده نمی‌شود
    assert bot.send_document.await_count == 1
    assert bot.send_document.await_args.kwargs["chat_id"] == 42
    async with db() as s:
        row = await s.get(Invoice, inv_id)
        assert row.delivered_at == 5000 and row.delivery_error is None


async def test_delivery_failure_is_recorded_and_retried(db, tmp_path):
    p = await add_digital_product("قالب", "25", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    inv_id = await _paid_invoice(p.id)
    bot = MagicMock()
    bot.send_document = AsyncMock(side_effect=RuntimeError("network down"))

    assert await worker.deliver_paid(bot, now=5000) == 0
    async with db() as s:
        row = await s.get(Invoice, inv_id)
        assert row.delivered_at is None and "network down" in row.delivery_error
        assert row.delivery_attempts == 1

    bot.send_document = AsyncMock()  # اتصال برگشت
    assert await worker.deliver_paid(bot, now=5010) == 1


async def test_large_product_sends_presigned_link(db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MAX_TELEGRAM_UPLOAD", 100)
    for k, v in R2_ENV.items():
        monkeypatch.setenv(k, v)
    p = Product(name="big", description="", price=25, currency="USDT", stock=0, active=True,
                product_type="digital", price_usdt_micro=25_000_000, file_path=None,
                r2_key="products/big.zip", file_size=500)
    async with db() as s:
        s.add(p)
        await s.flush()
        pid = p.id
        await s.commit()
    await _paid_invoice(pid)
    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()

    assert await worker.deliver_paid(bot, now=5000) == 1
    bot.send_document.assert_not_awaited()
    text = bot.send_message.await_args.kwargs["text"]
    assert "X-Amz-Expires=300" in text


# ---------- فرمان خرید ----------

async def test_buy_creates_invoice_with_exact_amount(db, tmp_path, monkeypatch):
    p = await add_digital_product("قالب", "25", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})

    msg = MagicMock()
    msg.from_user.id = 42
    msg.answer = AsyncMock()
    await buy_mod.cmd_buy(msg, CommandObject(prefix="/", command="buy", args=str(p.id)))

    text = msg.answer.await_args.args[0]
    assert DEPOSIT in text and "USDT" in text and "BSC" in text.upper()
    async with db() as s:
        inv = (await s.execute(select(Invoice))).scalars().one()
        assert inv.product_id == p.id and inv.status == "PENDING"
        assert inv.expected_micro >= 25_000_000 + 10_000
    assert f"{inv.expected_micro / 1_000_000:.6f}" in text


async def test_buy_unknown_product_or_network(db, tmp_path, monkeypatch):
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})
    msg = MagicMock()
    msg.from_user.id = 42
    msg.answer = AsyncMock()
    await buy_mod.cmd_buy(msg, CommandObject(prefix="/", command="buy", args="999"))
    assert "در دسترس نیست" in msg.answer.await_args.args[0]
    await buy_mod.cmd_buy(msg, CommandObject(prefix="/", command="buy", args="1 base"))
    assert "فعال نیست" in msg.answer.await_args.args[0]


# ---------- سناریوی کامل: خرید → پرداخت → تأیید → تحویل ----------

class ChainRpc:
    """RPC جعلی با chainId درست و لاگ‌های قابل تنظیم."""

    tip = 100
    logs: list = []

    def __init__(self, url, client=None):
        pass

    async def chain_id(self):
        return 56

    async def block_number(self):
        return ChainRpc.tip

    async def get_transfer_logs(self, lo, hi, token, to_address):
        return [l for l in ChainRpc.logs if lo <= int(l["blockNumber"], 16) <= hi]

    async def aclose(self):
        pass


async def test_end_to_end_purchase_to_delivery(db, tmp_path, monkeypatch):
    from payments.usdt import TRANSFER_TOPIC0
    monkeypatch.setattr(worker, "RpcClient", ChainRpc)
    p = await add_digital_product("قالب کامل", "25", _zip(tmp_path), version="2.0",
                                  storage_dir=str(tmp_path / "s"))
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})

    # ۱) کاربر /buy می‌زند
    msg = MagicMock()
    msg.from_user.id = 42
    msg.answer = AsyncMock()
    await buy_mod.cmd_buy(msg, CommandObject(prefix="/", command="buy", args=str(p.id)))
    async with db() as s:
        inv = (await s.execute(select(Invoice))).scalars().one()
    amount_raw = inv.expected_micro * 10**12

    # ۲) کاربر دقیقاً همان مبلغ را روی BSC می‌فرستد (در بلاک ۹۹)
    ChainRpc.tip = 100
    ChainRpc.logs = [{
        "transactionHash": "0x" + "ee" * 32, "logIndex": "0x0", "blockNumber": hex(99),
        "topics": [TRANSFER_TOPIC0, "0x" + "0" * 24 + "11" * 20, "0x" + "0" * 24 + DEPOSIT[2:]],
        "data": "0x" + format(amount_raw, "064x"),
    }]
    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()

    # ۳) تیک اول: تراکنش دیده می‌شود ولی هنوز تأیید کافی نیست → چیزی ارسال نمی‌شود
    report = await worker.payment_tick(bot, {"bsc": BSC})
    assert report["delivered"] == 0
    bot.send_document.assert_not_awaited()

    # ۴) سه تأیید رسید → فایل تحویل می‌شود
    ChainRpc.tip = 101
    report = await worker.payment_tick(bot, {"bsc": BSC})
    assert report["delivered"] == 1
    assert bot.send_document.await_count == 1
    assert "قالب کامل" in bot.send_document.await_args.kwargs["caption"]

    # ۵) تیک بعدی: تکرار ارسال نمی‌شود
    await worker.payment_tick(bot, {"bsc": BSC})
    assert bot.send_document.await_count == 1
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        assert row.status == "PAID" and row.delivered_at is not None


# ---------- فرمان مالک /addproduct ----------

from handlers import owner as owner_mod  # noqa: E402


def _doc_message(user_id: int, caption: str, size: int = 1024):
    msg = MagicMock()
    msg.from_user.id = user_id
    msg.caption = caption
    msg.document.file_name = "product.zip"
    msg.document.file_size = size

    async def fake_download(doc, destination):
        destination.write_bytes(b"z" * size)
        return destination

    msg.bot.download = AsyncMock(side_effect=fake_download)
    msg.answer = AsyncMock()
    return msg


async def test_owner_can_add_product_from_bot(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "777")
    monkeypatch.setattr("payments.catalog.DEFAULT_STORAGE_DIR", str(tmp_path / "store"))
    msg = _doc_message(777, "/addproduct قالب داشبورد | 25 | 1.0.0 | قالب کامل | استفاده شخصی")
    await owner_mod.cmd_addproduct(msg)
    async with db() as s:
        p = (await s.execute(select(Product))).scalars().one()
    assert p.name == "قالب داشبورد" and p.price_usdt_micro == 25_000_000
    assert p.version == "1.0.0" and p.license_text == "استفاده شخصی"
    assert "شناسه" in msg.answer.await_args.args[0]


async def test_non_owner_is_rejected(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "777")
    msg = _doc_message(123, "/addproduct x | 5")
    await owner_mod.cmd_addproduct(msg)
    assert "فقط برای مالک" in msg.answer.await_args.args[0]
    async with db() as s:
        assert (await s.execute(select(Product))).scalars().all() == []


async def test_owner_disabled_when_env_missing(db, monkeypatch):
    monkeypatch.delenv("OWNER_TELEGRAM_ID", raising=False)
    msg = _doc_message(777, "/addproduct x | 5")
    await owner_mod.cmd_addproduct(msg)
    assert "فقط برای مالک" in msg.answer.await_args.args[0]


async def test_bad_caption_gets_usage(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "777")
    msg = _doc_message(777, "/addproduct فقط نام")
    await owner_mod.cmd_addproduct(msg)
    assert "فرمت" in msg.answer.await_args.args[0]


async def test_scan_never_requests_beyond_tip(db, monkeypatch):
    from payments import service as svc
    requested = []

    class TipRpc:
        async def chain_id(self):
            return 56

        async def block_number(self):
            return 500

        async def get_transfer_logs(self, lo, hi, token, to_address):
            requested.append((lo, hi))
            return []

    await svc.scan_once(BSC, TipRpc(), now=0)
    assert requested, "scan should request at least one range"
    assert max(hi for _, hi in requested) <= 499
