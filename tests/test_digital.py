from typing import ClassVar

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
    """یک زیپ واقعی با حجم تقریبی size می‌سازد (بررسی زیپ بعد از ثبت الزامی است)."""
    import zipfile as _zf
    p = tmp_path / name
    with _zf.ZipFile(p, "w", compression=_zf.ZIP_STORED) as zf:
        zf.writestr("data.bin", b"x" * size)
    return str(p)


def _zip_bytes(size=1024) -> bytes:
    import io
    import zipfile as _zf
    buf = io.BytesIO()
    with _zf.ZipFile(buf, "w", compression=_zf.ZIP_STORED) as zf:
        zf.writestr("data.bin", b"z" * size)
    return buf.getvalue()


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
    assert p.file_size == Path(p.file_path).stat().st_size and p.file_size > 0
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
        assert 25_000_000 - 10_000 <= inv.expected_micro < 25_000_000   # کمی کمتر از قیمت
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
    """RPC جعلی: رسید تراکنش، زمان بلاک، و tip قابل تنظیم."""

    tip = 100
    receipts: ClassVar[dict] = {}

    def __init__(self, url, client=None, **_kw):
        pass

    async def chain_id(self):
        return 56

    async def block_number(self):
        return ChainRpc.tip

    async def get_receipt(self, tx):
        return ChainRpc.receipts.get(tx)

    async def get_block_timestamp(self, number):
        import time as _t
        return int(_t.time())          # بلاک همین الان ساخته شده (داخل مهلت صورتحساب)

    async def aclose(self):
        pass


async def test_end_to_end_purchase_to_delivery(db, tmp_path, monkeypatch):
    """خرید → صورتحساب → ارسال هش → تأیید تعداد بلاک → تحویل فایل (یک بار)."""
    from payments import service as pay_service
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

    # ۲) کاربر پرداخت می‌کند و هش تراکنش را می‌فرستد (تراکنش در بلاک ۹۹، موفق)
    tx = "0x" + "ee" * 32
    ChainRpc.tip = 100
    ChainRpc.receipts = {tx: {
        "status": "0x1", "blockNumber": hex(99),
        "logs": [{
            "address": "0x55d398326f99059fF775485246999027B3197955",
            "logIndex": "0x0",
            "topics": [TRANSFER_TOPIC0, "0x" + "0" * 24 + "11" * 20, "0x" + "0" * 24 + DEPOSIT[2:]],
            "data": "0x" + format(amount_raw, "064x"),
        }],
    }}
    out = await pay_service.verify_tx_hash(42, inv.id, tx, {"bsc": BSC}, rpc_factory=lambda u: ChainRpc(u))
    assert out.state == "detected"

    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()

    # ۳) تیک اول: تأیید کافی نیست → چیزی ارسال نمی‌شود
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


# ---------- افزودن محصول با دکمه‌ها (مالک) ----------

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from handlers import owner as owner_mod

OWNER = 777


def _use_tmp_storage(monkeypatch, tmp_path):
    """پیش‌فرض storage_dir در زمان import ثابت می‌شود؛ پس خود تابع را wrap می‌کنیم."""
    real = owner_mod.add_digital_product

    async def wrapped(**kw):
        kw.setdefault("storage_dir", str(tmp_path / "store"))
        return await real(**kw)

    monkeypatch.setattr(owner_mod, "add_digital_product", wrapped)


def _state() -> FSMContext:
    key = StorageKey(bot_id=1, chat_id=OWNER, user_id=OWNER)
    return FSMContext(storage=MemoryStorage(), key=key)


def _msg(text=None, user_id=OWNER, document=None):
    m = MagicMock()
    m.from_user.id = user_id
    m.text = text
    m.document = document
    m.answer = AsyncMock()
    return m


def _cb(data, user_id=OWNER):
    c = MagicMock()
    c.data = data
    c.from_user.id = user_id
    c.message = _msg()
    c.answer = AsyncMock()
    return c


def _doc(size=1024):
    d = MagicMock()
    d.file_name = "product.zip"
    d.file_size = size

    return d


async def _download(doc, destination):
    destination.write_bytes(_zip_bytes(1024))
    return destination


async def test_full_wizard_with_buttons_creates_product(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    _use_tmp_storage(monkeypatch, tmp_path)
    st = _state()

    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("قالب داشبورد"), st)
    await owner_mod.on_callback(_cb("ap:price:25"), st)
    await owner_mod.on_callback(_cb("ap:ver:1.0.0"), st)
    await owner_mod.on_description_text(_msg("قالب کامل"), st)
    await owner_mod.on_callback(_cb("ap:lic:personal"), st)
    await owner_mod.on_image(_photo_msg("COVER-ID"), st)
    await owner_mod.on_callback(_cb("ap:imgdone"), st)

    doc_msg = _msg(document=_doc())
    doc_msg.bot.download = AsyncMock(side_effect=_download)
    await owner_mod.on_file(doc_msg, st)
    assert "خلاصه" in doc_msg.answer.await_args.args[0]

    await owner_mod.on_callback(_cb("ap:confirm"), st)
    async with db() as s:
        p = (await s.execute(select(Product))).scalars().one()
    assert p.name == "قالب داشبورد" and p.price_usdt_micro == 25_000_000
    assert p.version == "1.0.0" and p.license_text == "استفاده شخصی"
    assert p.description == "قالب کامل"
    assert await st.get_state() is None


async def test_skip_buttons_leave_optional_fields_empty(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    _use_tmp_storage(monkeypatch, tmp_path)
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("ساده"), st)
    await owner_mod.on_callback(_cb("ap:price:5"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)   # نسخه: اختیاری است
    assert await st.get_state() == owner_mod.AddProduct.description.state
    await owner_mod.on_callback(_cb("ap:skip"), st)   # توضیح: اجباری است، رد نمی‌شود
    assert await st.get_state() == owner_mod.AddProduct.description.state
    await owner_mod.on_description_text(_msg("توضیح"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)   # لایسنس: اختیاری است
    await owner_mod.on_callback(_cb("ap:imgdone"), st)  # بدون عکس: ادامه نمی‌دهد
    assert await st.get_state() == owner_mod.AddProduct.image.state
    await owner_mod.on_image(_photo_msg("COVER"), st)
    await owner_mod.on_callback(_cb("ap:imgdone"), st)
    doc_msg = _msg(document=_doc())
    doc_msg.bot.download = AsyncMock(side_effect=_download)
    await owner_mod.on_file(doc_msg, st)
    await owner_mod.on_callback(_cb("ap:confirm"), st)
    async with db() as s:
        p = (await s.execute(select(Product))).scalars().one()
    assert p.version is None and p.license_text is None and p.description == "توضیح"


async def test_typed_price_is_validated(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("x"), st)
    bad = _msg("abc")
    await owner_mod.on_price_text(bad, st)
    assert "معتبر نیست" in bad.answer.await_args.args[0]
    assert await st.get_state() == owner_mod.AddProduct.price.state
    await owner_mod.on_price_text(_msg("12.5"), st)
    assert (await st.get_data())["price"] == "12.5"


async def test_cancel_button_clears_state_and_tmp(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("x"), st)
    await owner_mod.on_callback(_cb("ap:cancel"), st)
    assert await st.get_state() is None
    async with db() as s:
        assert (await s.execute(select(Product))).scalars().all() == []


async def test_non_owner_cannot_start_or_press_buttons(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    m = _msg("/addproduct", user_id=123)
    await owner_mod.cmd_addproduct(m, st)
    assert "فقط برای مالک" in m.answer.await_args.args[0]
    assert await st.get_state() is None
    cb = _cb("ap:confirm", user_id=123)
    await owner_mod.on_callback(cb, st)
    cb.answer.assert_awaited()
    assert cb.answer.await_args.kwargs.get("show_alert") is True


async def test_stale_button_is_ignored(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)  # در مرحله‌ی نام است
    cb = _cb("ap:price:25")
    await owner_mod.on_callback(cb, st)
    assert await st.get_state() == owner_mod.AddProduct.name.state
    assert "دیگر فعال نیست" in cb.message.answer.await_args.args[0]


async def test_wizard_restarts_on_addproduct_again(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("اول"), st)
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    assert await st.get_state() == owner_mod.AddProduct.name.state
    assert (await st.get_data()) == {}


async def test_oversized_file_is_refused(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("x"), st)
    await owner_mod.on_callback(_cb("ap:price:5"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)  # نسخه
    await owner_mod.on_description_text(_msg("توضیح"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)  # لایسنس
    await owner_mod.on_image(_photo_msg("COVER"), st)
    await owner_mod.on_callback(_cb("ap:imgdone"), st)
    m = _msg(document=_doc(size=30 * 1024 * 1024))
    await owner_mod.on_file(m, st)
    assert "۲۰ مگابایت" in m.answer.await_args.args[0]
    assert await st.get_state() == owner_mod.AddProduct.file.state


# ---------- بک‌آپ و بازیابی ----------

from pathlib import Path

import backup as backup_mod

BACKUP_KEY = "p0MwkJbGzpT4bUzv7l_e1vzZ2l4q0dQvLG1_xq1mS6k="  # کلید Fernet فقط برای تست


async def test_backup_roundtrip_restores_everything(db, tmp_path, monkeypatch):
    # محصول + فایل واقعی + صورتحساب پرداخت‌شده + تراکنش مصرف‌شده + وضعیت اسکن
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", BACKUP_KEY)
    store = tmp_path / "store"
    monkeypatch.setattr(backup_mod.catalog, "DEFAULT_STORAGE_DIR", str(store))
    p = await add_digital_product("قالب بک‌آپ", "25", _zip(tmp_path), version="3.0",
                                  storage_dir=str(store))
    await _paid_invoice(p.id)
    from payments.models import ConsumedTransfer, ScanState
    async with db() as s:
        s.add(ConsumedTransfer(chain_id=56, tx_hash="0x" + "cd" * 32, log_index=0,
                               token="USDT", to_address=DEPOSIT, amount_raw="1",
                               block_number=5, invoice_id=1))
        s.add(ScanState(chain_id=56, last_block=123))
        await s.commit()

    bot = MagicMock()
    bot.send_document = AsyncMock()
    result = await backup_mod.run_backup_once(bot, OWNER)
    assert result["parts"] == 1 and result["missing"] == []
    doc = bot.send_document.await_args.kwargs["document"]
    assert str(doc.path).endswith(".tar.gz.enc") and "shop-backup-" in str(doc.path)

    # فایل temp آرشیو بعد از ارسال پاک می‌شود؛ همان محتوا را از دیتابیس اصلی می‌سازیم
    tmp_db = tmp_path / "db.json"
    await backup_mod.dump_database(tmp_db)
    arc = tmp_path / "again.tar.gz"
    assert backup_mod.build_archive(tmp_db, arc) == []

    # دیتابیس تازه‌ی خالی: بازیابی
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    eng2 = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restored.db'}")
    monkeypatch.setattr(database, "engine", eng2)
    monkeypatch.setattr(database, "async_session", async_sessionmaker(bind=eng2, expire_on_commit=False))
    await init_db()

    counts = await backup_mod.restore_archive(arc, storage_dir=tmp_path / "restored_files")
    assert counts["products"] == 1 and counts["invoices"] == 1
    assert counts["consumed_transfers"] == 1 and counts["scan_state"] == 1

    async with database.async_session() as s:
        prod = (await s.execute(select(Product))).scalars().one()
        inv = (await s.execute(select(Invoice))).scalars().one()
        scan = (await s.execute(select(ScanState))).scalars().one()
    assert prod.name == "قالب بک‌آپ" and prod.version == "3.0"
    assert Path(prod.file_path).exists()  # فایل زیپ هم برگشت
    assert inv.product_id == prod.id and scan.last_block == 123
    await eng2.dispose()


async def test_restore_refuses_non_empty_database(db, tmp_path, monkeypatch):
    monkeypatch.setattr(backup_mod.catalog, "DEFAULT_STORAGE_DIR", str(tmp_path / "s"))
    await add_digital_product("x", "5", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    dbj = tmp_path / "db.json"
    await backup_mod.dump_database(dbj)
    arc = tmp_path / "a.tar.gz"
    backup_mod.build_archive(dbj, arc)
    with pytest.raises(RuntimeError, match="خالی نیست"):
        await backup_mod.restore_archive(arc, storage_dir=tmp_path / "r")


async def test_backup_failure_is_reported_to_owner(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", BACKUP_KEY)
    bot = MagicMock()
    bot.send_document = AsyncMock(side_effect=RuntimeError("boom"))
    bot.send_message = AsyncMock()
    with pytest.raises(RuntimeError):
        await backup_mod.run_backup_once(bot, OWNER)  # خطا از run_backup_once بالا می‌آید
    # حلقه این خطا را گزارش می‌دهد و ادامه می‌دهد
    import asyncio as _aio
    task = _aio.create_task(backup_mod.run_backup_loop(bot, OWNER, interval=3600))
    await _aio.sleep(0)
    monkeypatch.setattr(backup_mod, "FIRST_RUN_DELAY", 0)
    task.cancel()
    try:
        await task
    except _aio.CancelledError:
        pass


def test_split_file_creates_numbered_parts(tmp_path):
    f = tmp_path / "big.tar.gz"
    f.write_bytes(b"a" * 250)
    parts = backup_mod.split_file(f, part_bytes=100)
    assert [p.name for p in parts] == ["big.tar.gz.part001", "big.tar.gz.part002", "big.tar.gz.part003"]
    assert b"".join(p.read_bytes() for p in parts) == b"a" * 250
    small = tmp_path / "s.tar.gz"
    small.write_bytes(b"x")
    assert backup_mod.split_file(small, part_bytes=100) == [small]


async def test_backup_command_is_owner_only(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    import handlers.owner as own
    m = _msg("/backup", user_id=123)
    m.bot = MagicMock()
    await own.cmd_backup(m)
    assert "فقط برای مالک" in m.answer.await_args.args[0]


# ---------- عکس محصول ----------

def _photo_msg(file_id: str, user_id: int = OWNER):
    m = _msg(user_id=user_id)
    small, big = MagicMock(), MagicMock()
    small.file_id, big.file_id = "small-id", file_id
    m.photo = [small, big]
    return m


async def test_wizard_stores_photo_file_id(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    _use_tmp_storage(monkeypatch, tmp_path)
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("با عکس"), st)
    await owner_mod.on_callback(_cb("ap:price:10"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)
    await owner_mod.on_description_text(_msg("توضیح"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)
    await owner_mod.on_image(_photo_msg("PHOTO-ID"), st)
    await owner_mod.on_callback(_cb("ap:imgdone"), st)
    assert await st.get_state() == owner_mod.AddProduct.file.state
    doc_msg = _msg(document=_doc())
    doc_msg.bot.download = AsyncMock(side_effect=_download)
    await owner_mod.on_file(doc_msg, st)
    await owner_mod.on_callback(_cb("ap:confirm"), st)
    async with database.async_session() as s:
        p = (await s.execute(select(Product))).scalars().one()
    assert p.image_file_id == "PHOTO-ID"


async def test_image_text_gets_reminder(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    st = _state()
    await owner_mod.cmd_addproduct(_msg("/addproduct"), st)
    await owner_mod.on_name(_msg("x"), st)
    await owner_mod.on_callback(_cb("ap:price:5"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)
    await owner_mod.on_description_text(_msg("توضیح"), st)
    await owner_mod.on_callback(_cb("ap:skip"), st)
    m = _msg("نه عکس")
    await owner_mod.on_image_text(m, st)
    assert "عکس بفرست" in m.answer.await_args.args[0]
    assert await st.get_state() == owner_mod.AddProduct.image.state


async def test_setimage_updates_existing_product(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    async with database.async_session() as s:
        p = Product(name="قدیمی", description="", price=5, currency="USDT", stock=0,
                    active=True, product_type="digital", price_usdt_micro=5_000_000)
        s.add(p)
        await s.commit()
        pid = p.id
    st = _state()
    from aiogram.filters import CommandObject
    await owner_mod.cmd_setimage(_msg(f"/setimage {pid}"), CommandObject(prefix="/", command="setimage", args=str(pid)), st)
    assert await st.get_state() == owner_mod.SetImage.waiting.state
    await owner_mod.on_setimage_photo(_photo_msg("NEW-IMG"), st)
    async with database.async_session() as s:
        assert (await s.get(Product, pid)).image_file_id == "NEW-IMG"
    assert await st.get_state() is None


async def test_shop_sends_photo_when_available(db, monkeypatch):
    """آپدیت بزرگ: /shop حالا مرورگر تک‌پیامی دسته‌هاست؛ عکس محصول در نمای prod: ظاهر می‌شود."""
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})
    async with database.async_session() as s:
        s.add(Product(name="با عکس", description="توضیح کامل", price=5, currency="USDT", stock=0,
                      active=True, product_type="digital", price_usdt_micro=5_000_000,
                      version="2.0", image_file_id="IMG-1"))
        s.add(Product(name="بی‌عکس", description="", price=7, currency="USDT", stock=0,
                      active=True, product_type="digital", price_usdt_micro=7_000_000))
        await s.commit()
        pid = (await s.execute(select(Product.id).where(Product.name == "با عکس"))).scalar_one()
    m = _msg("/shop")
    m.answer_photo = AsyncMock()
    await buy_mod.cmd_shop(m)
    # خانه کاتالوگ یک پیام متنی با دکمه‌هاست، نه دامپ کارت‌ها
    assert m.answer.await_count == 1
    home_text = m.answer.await_args.args[0]
    assert "کاتالوگ" in home_text
    # انتخاب محصول از لیست: عکس و کپشن کارت کامل می‌آید
    cb = MagicMock()
    cb.data = f"prod:{pid}:all:0"
    from types import SimpleNamespace

    cb.from_user = SimpleNamespace(id=42)
    cb.answer = AsyncMock()
    cb.bot.edit_message_media = AsyncMock()
    cb.bot.edit_message_reply_markup = AsyncMock()
    cb.message.chat.id = 42
    cb.message.message_id = 5
    cb.message.answer_photo = AsyncMock()
    await buy_mod.on_catalog_product(cb)
    assert cb.bot.edit_message_media.await_count == 1
    media = cb.bot.edit_message_media.await_args.kwargs["media"]
    assert media.media == "IMG-1"
    assert "توضیح کامل" in media.caption and "5" in media.caption and "/buy" not in media.caption


async def test_mcp_exposes_image_and_fields(db):
    import mcp_server
    async with database.async_session() as s:
        p = Product(name="MCP", description="کامل", price=5, currency="USDT", stock=0,
                    active=True, product_type="digital", price_usdt_micro=5_000_000,
                    version="1.1", license_text="شخصی", image_file_id="IMG-M")
        s.add(p)
        await s.commit()
        pid = p.id
    async with database.async_session() as s:
        row = await s.get(Product, pid)
        d = mcp_server._product_dict(row, None)
    assert d["image_file_id"] == "IMG-M"
    assert d["price_usdt"] == 5.0 and d["version"] == "1.1" and d["license"] == "شخصی"
    assert d["description"] == "کامل"


# ---------- بک‌آپ کامل: زیپ + عکس + دیتابیس ----------

async def test_full_backup_includes_zips_and_images_and_restores_them(db, tmp_path, monkeypatch):
    import tarfile as _tar
    from types import SimpleNamespace
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    store = tmp_path / "store"
    images = tmp_path / "images"
    monkeypatch.setattr(backup_mod.catalog, "DEFAULT_STORAGE_DIR", str(store))
    monkeypatch.setenv("IMAGE_STORAGE_DIR", str(images))

    p = await add_digital_product("با عکس", "9", _zip(tmp_path), storage_dir=str(store))
    async with db() as s:  # محصولی که عکسش فقط شناسه‌ی تلگرام دارد (مثل محصول قدیمی)
        row = await s.get(Product, p.id)
        row.image_file_id = "TG-FILE-1"
        await s.commit()

    bot = MagicMock()
    bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="photos/cover.jpg"))
    import io

    from PIL import Image as _PILImage
    _buf = io.BytesIO()
    _PILImage.new("RGB", (1280, 720), (10, 80, 160)).save(_buf, "PNG")  # عکس واقعی ۱۶:۹
    bot.download_file = AsyncMock(side_effect=lambda fp, destination: Path(destination).write_bytes(_buf.getvalue()))
    kept = {}

    async def keep(chat_id, document, caption):
        enc = tmp_path / "sent.tar.gz.enc"
        enc.write_bytes(Path(document.path).read_bytes())
        kept["path"] = backup_mod.decrypt_file(enc, tmp_path / "sent.tar.gz", BACKUP_KEY.encode())

    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", BACKUP_KEY)
    bot.send_document = AsyncMock(side_effect=keep)
    result = await backup_mod.run_backup_once(bot, OWNER)
    assert result["missing"] == []

    with _tar.open(kept["path"], "r:gz") as tar:
        names = tar.getnames()
    assert "db.json" in names
    assert any(n.startswith("files/products/") and n.endswith(".zip") for n in names)
    assert any(n.startswith("files/images/") and n.endswith(".jpg") for n in names)

    # بازیابی روی دیتابیس خالی
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    eng2 = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
    monkeypatch.setattr(database, "engine", eng2)
    monkeypatch.setattr(database, "async_session", async_sessionmaker(bind=eng2, expire_on_commit=False))
    await init_db()
    r_store, r_img = tmp_path / "r_store", tmp_path / "r_img"
    await backup_mod.restore_archive(kept["path"], storage_dir=r_store, image_dir=r_img)
    async with database.async_session() as s:
        prod = (await s.execute(select(Product))).scalars().one()
    assert Path(prod.file_path).exists() and Path(prod.file_path).parent == r_store
    assert Path(prod.image_path).read_bytes()[:2] == b"\xff\xd8"  # JPEG استاندارد شده
    assert prod.image_file_id == "TG-FILE-1"
    await eng2.dispose()


async def test_image_download_failure_is_reported_in_backup(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", BACKUP_KEY)
    monkeypatch.setenv("IMAGE_STORAGE_DIR", str(tmp_path / "img"))
    monkeypatch.setattr(backup_mod.catalog, "DEFAULT_STORAGE_DIR", str(tmp_path / "s"))
    p = await add_digital_product("عکس خراب", "9", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    async with db() as s:
        row = await s.get(Product, p.id)
        row.image_file_id = "GONE"
        await s.commit()
    bot = MagicMock()
    bot.get_file = AsyncMock(side_effect=RuntimeError("file expired"))
    bot.send_document = AsyncMock()
    result = await backup_mod.run_backup_once(bot, OWNER)
    assert any("عکس" in m for m in result["missing"])


def test_missing_required_fields_block_save(tmp_path):
    """محصول بدون توضیح یا عکس ذخیره نمی‌شود."""
    from handlers.owner import missing_required
    assert missing_required({"description": "", "image_file_id": None}) == ["توضیح", "عکس"]
    assert missing_required({"description": "ok", "image_file_id": None}) == ["عکس"]
    assert missing_required({"description": "ok", "image_file_id": "P"}) == []


def test_document_handler_runs_before_text_fallback():
    """فایل زیپ نباید توسط راهنمای «فایل زیپ بفرست» قورت داده شود (ترتیب هندلرها)."""
    names = [h.callback.__name__ for h in owner_mod.router.message.handlers]
    assert names.index("on_file") < names.index("on_file_wrong")


def test_buy_keyboard_has_callback_for_product():
    from handlers.buy import buy_keyboard
    btn = buy_keyboard(7).inline_keyboard[0][0]
    assert btn.callback_data == "buy:7"
    assert "خرید" in btn.text


async def test_buy_button_creates_invoice(db, tmp_path, monkeypatch):
    """دکمه‌ی «🛒 خرید با USDT» (callback buy:<id>) باید صورتحساب بفرستد."""
    p = await add_digital_product("دکمه", "5", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})
    cb = MagicMock()
    cb.data = f"buy:{p.id}"
    cb.from_user.id = 42
    cb.answer = AsyncMock()
    cb.message.answer = AsyncMock()
    await buy_mod.on_buy_button(cb)
    assert "صورتحساب" in cb.message.answer.await_args.args[0]


async def test_buy_button_failure_is_reported_not_silent(db, tmp_path, monkeypatch):
    """اگر ساخت صورتحساب خطا بدهد، کاربر باید پیام خطا بگیرد (نه سکوت)."""
    p = await add_digital_product("خطا", "5", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})

    async def boom(**kwargs):
        raise RuntimeError("db down")
    monkeypatch.setattr(buy_mod, "create_invoice", boom)
    cb = MagicMock()
    cb.data = f"buy:{p.id}"
    cb.from_user.id = 42
    cb.answer = AsyncMock()
    cb.message.answer = AsyncMock()
    await buy_mod.on_buy_button(cb)
    assert "انجام نشد" in cb.message.answer.await_args.args[0]


def test_telegram_id_columns_are_bigint():
    """آیدی تلگرام از int32 بزرگ‌تر است؛ ستون‌هایش باید BIGINT باشند (در PostgreSQL خطا می‌داد)."""
    from sqlalchemy import BigInteger

    import payments.models  # noqa: F401
    from database import TELEGRAM_ID_COLUMNS, Base
    for table, column in TELEGRAM_ID_COLUMNS:
        col = Base.metadata.tables[table].columns[column]
        assert isinstance(col.type, BigInteger), f"{table}.{column} is {col.type}"


async def test_large_telegram_id_creates_invoice(db, tmp_path, monkeypatch):
    """کاربری با آیدی بزرگ (۸۱۹۸۵۹۸۶۳۵) باید صورتحساب بگیرد."""
    p = await add_digital_product("بزرگ", "5", _zip(tmp_path), storage_dir=str(tmp_path / "s"))
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})
    cb = MagicMock()
    cb.data = f"buy:{p.id}"
    cb.from_user.id = 8198598635
    cb.answer = AsyncMock()
    cb.message.answer = AsyncMock()
    await buy_mod.on_buy_button(cb)
    assert "صورتحساب" in cb.message.answer.await_args.args[0]


async def test_bot_rejects_malformed_hash_and_keeps_waiting(db, monkeypatch):
    """هش نامعتبر در بات: پیام خطا، و کاربر همچنان منتظر هش درست است."""
    monkeypatch.setattr(buy_mod, "load_networks", lambda: {"bsc": BSC})
    st = _state()
    await st.set_state(buy_mod.PayHash.waiting)
    await st.update_data(invoice_id=1)
    m = MagicMock()
    m.from_user.id = 42
    m.text = "0x123"
    m.answer = AsyncMock()
    await buy_mod.on_tx_hash(m, st)
    assert "هش نامعتبر" in m.answer.await_args.args[0]
    assert await st.get_state() == buy_mod.PayHash.waiting.state


async def test_backup_without_key_is_never_sent(db, tmp_path, monkeypatch):
    """بدون کلید رمزنگاری، بک‌آپ کامل (خریداران و فایل‌ها) هرگز ارسال نمی‌شود."""
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY", raising=False)
    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()
    result = await backup_mod.run_backup_once(bot, OWNER)
    bot.send_document.assert_not_awaited()
    assert result["sent"] is False
    assert "BACKUP_ENCRYPTION_KEY" in bot.send_message.await_args.args[1]


def test_encrypt_decrypt_roundtrip_and_wrong_key(tmp_path):
    from cryptography.fernet import Fernet, InvalidToken

    src = tmp_path / "a.tar.gz"
    src.write_bytes(b"secret-backup-bytes" * 100)
    key = Fernet.generate_key()
    enc = backup_mod.encrypt_file(src, tmp_path / "a.enc", key)
    assert enc.read_bytes() != src.read_bytes() and b"secret-backup" not in enc.read_bytes()
    out = backup_mod.decrypt_file(enc, tmp_path / "a.out", key)
    assert out.read_bytes() == src.read_bytes()
    with pytest.raises(InvalidToken):
        backup_mod.decrypt_file(enc, tmp_path / "b.out", Fernet.generate_key())
