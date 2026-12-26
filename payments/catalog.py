"""ثبت محصول دیجیتال (فایل زیپ + قیمت USDT). فقط توسط مالک فروشگاه اجرا می‌شود."""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Optional

import zipfile

from database import Product, get_session
from payments import storage
from payments.usdt import PaymentError, usdt_to_micro

DEFAULT_STORAGE_DIR = os.getenv(
    "DIGITAL_STORAGE_DIR",
    str(Path(__file__).resolve().parent.parent / "storage" / "products"),
)


def image_dir() -> Path:
    """پوشه‌ی عکس‌ها: کنار پوشه‌ی فایل‌های زیپ (مثلاً /data/images)، یا IMAGE_STORAGE_DIR."""
    explicit = os.getenv("IMAGE_STORAGE_DIR")
    if explicit:
        return Path(explicit)
    return Path(DEFAULT_STORAGE_DIR).parent / "images"


async def store_image(bot, file_id: str, target_dir: Path | None = None) -> str:
    """عکس تلگرام را دانلود و روی دیسک ذخیره می‌کند. مسیر فایل را برمی‌گرداند."""
    target = Path(target_dir) if target_dir else image_dir()
    target.mkdir(parents=True, exist_ok=True)
    tg_file = await bot.get_file(file_id)
    ext = Path(tg_file.file_path or "").suffix.lower() or ".jpg"
    dest = target / f"{uuid.uuid4().hex}{ext}"
    await bot.download_file(tg_file.file_path, destination=dest)
    return str(dest)


async def add_digital_product(
    name: str,
    price_usdt: str,
    file_path: str,
    description: str = "",
    version: Optional[str] = None,
    license_text: Optional[str] = None,
    storage_dir: str = DEFAULT_STORAGE_DIR,
    image_file_id: Optional[str] = None,
    image_path: Optional[str] = None,
    tags: Optional[str] = None,
    category_id: Optional[int] = None,
    active: bool = True,
) -> Product:
    name = (name or "").strip()
    if not name:
        raise PaymentError("نام محصول خالی است")
    price_micro = usdt_to_micro(price_usdt)

    src = Path(file_path)
    if not src.is_file():
        raise PaymentError(f"فایل پیدا نشد: {file_path}")
    size = src.stat().st_size
    if size == 0:
        raise PaymentError("فایل خالی است")
    if not zipfile.is_zipfile(src):
        raise PaymentError("فایل زیپ معتبر نیست")
    with zipfile.ZipFile(src) as zf:
        if zf.testzip() is not None:
            raise PaymentError("فایل زیپ خراب است")

    key = f"{uuid.uuid4().hex}{src.suffix.lower() if src.suffix else '.bin'}"
    r2_key: Optional[str] = None
    if size > storage.MAX_TELEGRAM_UPLOAD:
        if not storage.r2_configured():
            raise PaymentError(
                "فایل بزرگ‌تر از ۵۰ مگابایت است؛ برای ارسال باید Cloudflare R2 تنظیم شود"
            )
        storage.upload_file(str(src), key)
        r2_key = key

    dest_dir = Path(storage_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / key
    shutil.copy2(src, dest)

    async with get_session() as s:
        product = Product(
            name=name,
            description=description or "",
            price=price_micro / 1_000_000,
            currency="USDT",
            stock=0,
            active=active,
            product_type="digital",
            price_usdt_micro=price_micro,
            file_path=str(dest),
            r2_key=r2_key,
            file_size=size,
            version=version,
            license_text=license_text,
            image_file_id=image_file_id,
            image_path=image_path,
            tags=tags,
            category_id=category_id,
        )
        s.add(product)
        await s.flush()
        return product


def effective_price_micro(product: Product) -> int:
    """قیمت قابل پرداخت: قیمت تخفیفی اگر باشد، وگرنه قیمت اصلی."""
    return product.sale_price_usdt_micro or product.price_usdt_micro
