"""فرمان مالک: ثبت محصول دیجیتال از داخل بات با ارسال فایل زیپ.

استفاده: فایل زیپ را بفرست و در کپشن بنویس:
  /addproduct نام | قیمت_USDT | نسخه | توضیح | متن_لایسنس
فقط برای شناسه‌ی تلگرام OWNER_TELEGRAM_ID کار می‌کند.
"""
import os
import tempfile
from pathlib import Path

from aiogram import F, Router
from aiogram.types import Message

from payments.catalog import add_digital_product
from payments.usdt import PaymentError

router = Router()


def _owner_id() -> int | None:
    raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return int(raw) if raw.isdigit() else None


def _parse_caption(caption: str) -> list[str]:
    body = caption.split(maxsplit=1)[1] if " " in caption.strip() else ""
    return [part.strip() for part in body.split("|")]


@router.message(F.document, F.caption.startswith("/addproduct"))
async def cmd_addproduct(message: Message) -> None:
    owner = _owner_id()
    if owner is None or message.from_user is None or message.from_user.id != owner:
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return

    parts = _parse_caption(message.caption or "")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        await message.answer(
            "فرمت: /addproduct نام | قیمت_USDT | نسخه | توضیح | لایسنس\n"
            "مثال: /addproduct قالب داشبورد | 25 | 1.0.0 | قالب کامل | استفاده شخصی"
        )
        return
    name, price = parts[0], parts[1]
    version = parts[2] if len(parts) > 2 and parts[2] else None
    description = parts[3] if len(parts) > 3 else ""
    license_text = parts[4] if len(parts) > 4 and parts[4] else None

    doc = message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await message.answer(
            "فایل بزرگ‌تر از ۲۰ مگابایت است. بات تلگرام نمی‌تواند چنین فایلی را دریافت کند."
        )
        return

    filename = doc.file_name or "product.zip"
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / filename
        await message.bot.download(doc, destination=local)
        try:
            product = await add_digital_product(
                name=name, price_usdt=price, file_path=str(local),
                description=description, version=version, license_text=license_text,
            )
        except PaymentError as exc:
            await message.answer(f"⚠️ {exc}")
            return

    await message.answer(
        f"✅ محصول ثبت شد.\n"
        f"شناسه: {product.id}\nنام: {name}\nقیمت: {price} USDT\n"
        f"خریداران با /buy {product.id} خرید می‌کنند."
    )
