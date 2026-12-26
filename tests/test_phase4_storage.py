"""فاز ۴ تحویل/Storage: سقف محافظه‌کارانه تلگرام، اندازه واقعی فایل، خطاهای روشن، هشدار استارتاپ."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import Product
from payments import storage, worker
from payments.models import Invoice

OWNER = 555004
BUYER = 777004
R2_ENV = ("R2_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")


def _product(**kw) -> Product:
    base = dict(name="محصول", description="", price=1, currency="USDT", stock=0, active=True,
                product_type="digital", price_usdt_micro=1_000_000,
                file_path=None, file_size=None, r2_key=None, version=None, license_text=None)
    base.update(kw)
    return Product(**base)


def _bot():
    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()
    return bot


def test_max_telegram_upload_is_decimal_50mb():
    assert storage.MAX_TELEGRAM_UPLOAD == 50_000_000


async def test_send_product_direct_uses_actual_size_not_recorded(tmp_path):
    f = tmp_path / "small.zip"
    f.write_bytes(b"x" * 100)
    bot = _bot()
    # file_size ثبت‌شده غلط و بزرگ است، اما فایل واقعی کوچک است -> ارسال مستقیم
    await worker._send_product(bot, BUYER, _product(file_path=str(f), file_size=999_999_999))
    bot.send_document.assert_awaited_once()
    bot.send_message.assert_not_awaited()
    doc = bot.send_document.await_args.kwargs["document"]
    assert str(doc.path).endswith("small.zip")


async def test_send_product_band_file_uses_presign(tmp_path, monkeypatch):
    f = tmp_path / "band.zip"
    with open(f, "wb") as fh:
        fh.truncate(storage.MAX_TELEGRAM_UPLOAD + 1)   # فایل sparse؛ اندازه واقعی ملاک است
    monkeypatch.setattr(worker.storage, "presign_get", lambda key: "https://r2.example/dl")
    bot = _bot()
    await worker._send_product(bot, BUYER, _product(
        file_path=str(f), file_size=storage.MAX_TELEGRAM_UPLOAD + 1, r2_key="k/band.zip"))
    bot.send_document.assert_not_awaited()
    text = bot.send_message.await_args.kwargs["text"]
    assert "https://r2.example/dl" in text


async def test_send_product_large_without_r2_key_is_clear_error():
    bot = _bot()
    with pytest.raises(worker.DeliveryError, match="R2"):
        await worker._send_product(bot, BUYER, _product(
            file_size=storage.MAX_TELEGRAM_UPLOAD + 1, file_path=None, r2_key=None))
    bot.send_document.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_send_product_missing_local_file_is_clear_error():
    bot = _bot()
    with pytest.raises(worker.DeliveryError, match="دیسک"):
        await worker._send_product(bot, BUYER, _product(
            file_path="/nonexistent/definitely-missing.zip", file_size=100))
    bot.send_document.assert_not_awaited()


async def test_send_product_presign_config_error_wrapped(monkeypatch):
    def boom(_key):
        raise storage.StorageError("R2 تنظیم نشده است")
    monkeypatch.setattr(worker.storage, "presign_get", boom)
    bot = _bot()
    with pytest.raises(worker.DeliveryError, match="R2"):
        await worker._send_product(bot, BUYER, _product(
            file_size=storage.MAX_TELEGRAM_UPLOAD + 1, file_path=None, r2_key="k/x.zip"))


# ---------- هشدار استارتاپ ----------

@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ph4.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await database.init_db()
    yield factory
    await engine.dispose()


async def test_startup_check_warns_large_product_without_r2(db, tmp_path, monkeypatch):
    existing_dir = tmp_path / "products"
    existing_dir.mkdir()
    monkeypatch.setattr(worker.catalog, "DEFAULT_STORAGE_DIR", str(existing_dir))
    async with db() as s:
        s.add(_product(file_size=storage.MAX_TELEGRAM_UPLOAD + 1))
        await s.commit()
    for k in R2_ENV:
        monkeypatch.delenv(k, raising=False)
    bot = _bot()
    await worker._startup_storage_check(bot)
    assert bot.send_message.await_count == 1
    assert "R2" in bot.send_message.await_args.args[1]

    for k in R2_ENV:
        monkeypatch.setenv(k, "dummy")
    bot2 = _bot()
    await worker._startup_storage_check(bot2)
    bot2.send_message.assert_not_awaited()


async def test_startup_check_warns_missing_product_dir(db, tmp_path, monkeypatch):
    monkeypatch.setattr(worker.catalog, "DEFAULT_STORAGE_DIR", str(tmp_path / "no-such-dir"))
    for k in R2_ENV:
        monkeypatch.setenv(k, "dummy")
    bot = _bot()
    await worker._startup_storage_check(bot)
    assert bot.send_message.await_count == 1
    assert "پوشه" in bot.send_message.await_args.args[1]


async def test_missing_file_delivery_alerts_owner_once_with_clear_error(db, monkeypatch):
    async with db() as s:
        prod = _product(file_path="/nonexistent/missing.zip", file_size=100)
        s.add(prod)
        await s.flush()
        s.add(Invoice(user_id=BUYER, product_id=prod.id, network="bsc", token="USDT",
                      deposit_address="0x" + "1" * 40, expected_micro=999_000, status="PAID",
                      created_at=1, expires_at=2))
        await s.commit()

    bot = _bot()
    for tick in range(worker.MAX_DELIVERY_ATTEMPTS):
        assert await worker.deliver_paid(bot, now=10_000 + tick) == 0

    async with db() as s:
        inv = (await s.execute(select(Invoice))).scalars().one()
    assert inv.delivery_attempts == worker.MAX_DELIVERY_ATTEMPTS
    assert "دیسک" in (inv.delivery_error or "")
    owner_alerts = [c for c in bot.send_message.await_args_list if "تحویل خودکار ناموفق" in c.args[1]]
    assert len(owner_alerts) == 1
    assert "دیسک" in owner_alerts[0].args[1]
