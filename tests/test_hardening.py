"""تست‌های سخت‌سازی از ممیزی: حد پیام تلگرام، حافظه‌ی محدود، بررسی زیپ، کانتینر غیر-root."""
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from database import Product
from handlers import chat as chat_mod
from handlers import owner as owner_mod
from payments import worker


def _product(license_text):
    return Product(name="دژبان", description="", price=1, currency="USDT", stock=0, active=True,
                   product_type="digital", version="1.4.0", license_text=license_text,
                   r2_key="k/x.zip", file_size=50 * 1024 * 1024, file_path=None)


@pytest.mark.asyncio
async def test_delivery_text_always_fits_telegram_limit(monkeypatch):
    monkeypatch.setattr(worker.storage, "presign_get", lambda key: "https://r2.example/" + "x" * 900)
    bot = MagicMock(send_message=AsyncMock())
    await worker._send_product(bot, 1, _product("ل" * 3900))
    text = bot.send_message.await_args.kwargs["text"]
    assert len(text) <= worker.TELEGRAM_TEXT_LIMIT
    assert text.endswith("x" * 900)  # لینک کامل و سالم می‌ماند


@pytest.mark.asyncio
async def test_delivery_short_text_is_untouched(monkeypatch):
    monkeypatch.setattr(worker.storage, "presign_get", lambda key: "https://r2.example/abc")
    bot = MagicMock(send_message=AsyncMock())
    await worker._send_product(bot, 1, _product("کوتاه"))
    text = bot.send_message.await_args.kwargs["text"]
    assert "کوتاه" in text and "…" not in text.split("لینک")[0]


def test_chat_state_is_bounded(monkeypatch):
    monkeypatch.setattr(chat_mod, "MAX_TRACKED_USERS", 3)
    chat_mod._last_call.clear()
    chat_mod._day_calls.clear()
    chat_mod._history.clear()
    for uid in range(10):
        chat_mod._allow_call(uid, now=1_000_000.0 + uid * 10)
        chat_mod._get_history(uid)
    assert len(chat_mod._last_call) <= 3
    assert len(chat_mod._day_calls) <= 3
    assert len(chat_mod._history) <= 3
    assert 9 in chat_mod._history  # جدیدترین‌ها نگه داشته می‌شوند


def test_check_zip_accepts_valid_and_rejects_others(tmp_path):
    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("a.txt", "hello")
    assert owner_mod._check_zip(good) == 1

    plain = tmp_path / "plain.zip"
    plain.write_bytes(b"not a zip at all")
    with pytest.raises(ValueError):
        owner_mod._check_zip(plain)


def test_dockerfile_runs_as_non_root():
    text = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    assert "USER app" in text and "useradd" in text
