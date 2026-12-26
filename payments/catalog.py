"""ثبت محصول دیجیتال (فایل زیپ + قیمت USDT). فقط توسط مالک فروشگاه اجرا می‌شود."""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Optional

from database import Product, get_session
from payments import storage
from payments.usdt import PaymentError, usdt_to_micro

DEFAULT_STORAGE_DIR = os.getenv(
    "DIGITAL_STORAGE_DIR",
    str(Path(__file__).resolve().parent.parent / "storage" / "products"),
)


async def add_digital_product(
    name: str,
    price_usdt: str,
    file_path: str,
    description: str = "",
    version: Optional[str] = None,
    license_text: Optional[str] = None,
    storage_dir: str = DEFAULT_STORAGE_DIR,
    image_file_id: Optional[str] = None,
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
            active=True,
            product_type="digital",
            price_usdt_micro=price_micro,
            file_path=str(dest),
            r2_key=r2_key,
            file_size=size,
            version=version,
            license_text=license_text,
            image_file_id=image_file_id,
        )
        s.add(product)
        await s.flush()
        return product
