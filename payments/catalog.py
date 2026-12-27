"""ثبت محصول دیجیتال (فایل زیپ + قیمت USDT). فقط توسط مالک فروشگاه اجرا می‌شود."""
from __future__ import annotations

import asyncio
import os
import shutil
import uuid
import zipfile
from pathlib import Path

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


# ---------- عکس محصول: استاندارد نمایش در تلگرام ----------
# تلگرام عکس‌های خیلی کشیده را برش می‌دهد و عکس‌های بزرگ را کند نمایش می‌دهد.
# پس هر عکس قبل از ذخیره به یک فرم استاندارد تبدیل می‌شود:
#   - JPEG، RGB، بدون اطلاعات چرخش EXIF
#   - نسبت ابعاد بین ۱:۲ تا ۲:۱ (اگر خیلی کشیده بود، از وسط برش می‌خورد)
#   - ضلع بلندتر حداکثر ۱۲۸۰ پیکسل
#   - ضلع کوتاه‌تر حداقل ۳۲۰ پیکسل (کمتر از آن برای فروش مناسب نیست)
#   - حجم خروجی معمولاً زیر ۵۰۰ کیلوبایت
IMAGE_MIN_SIDE = 320
IMAGE_MAX_SIDE = 1280
IMAGE_MAX_ASPECT = 2.0
IMAGE_UPLOAD_MAX_BYTES = 10 * 1024 * 1024   # سقف دانلود عکس از تلگرام برای بات
IMAGE_MAX_PIXELS = 30_000_000               # سقف مساحت عکس (پیکسل)
IMAGE_SIZE_HINT = "افقی ۱۶:۹ مثل ۱۲۸۰×۷۲۰ بهترین نمایش را دارد؛ حداقل ۳۲۰ پیکسل، حداکثر ۱۰ مگابایت."


class ImageError(PaymentError):
    """عکس برای فروش مناسب نیست (خیلی کوچک، خیلی بزرگ یا خراب)."""


def normalize_image(src: Path, dest: Path) -> Path:
    """عکس ورودی را به فرم استاندارد JPEG تبدیل می‌کند."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    from PIL.Image import DecompressionBombError

    # سقف صریح پیکسل: حدود ۳۰ مگاپیکسل برای یک عکس فروشگاه کافی است و از عکس‌های بمب جلوگیری می‌کند
    Image.MAX_IMAGE_PIXELS = IMAGE_MAX_PIXELS
    try:
        with Image.open(src) as raw:
            im = ImageOps.exif_transpose(raw).convert("RGB")
    except DecompressionBombError as exc:
        raise ImageError("ابعاد عکس خیلی بزرگ است. عکسی با حداکثر ۶۰۰۰×۵۰۰۰ پیکسل بفرستید.") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise ImageError("فایل عکس خراب است یا فرمت آن پشتیبانی نمی‌شود. عکس JPG یا PNG بفرستید.") from exc

    w, h = im.size
    if min(w, h) < IMAGE_MIN_SIDE:
        raise ImageError(f"عکس خیلی کوچک است ({w}×{h}). حداقل ضلع ۳۲۰ پیکسل لازم است. {IMAGE_SIZE_HINT}")

    # برش مرکزی برای نسبت‌های خیلی کشیده تا تلگرام چیزی را پنهان نکند
    if w / h > IMAGE_MAX_ASPECT:
        new_w = int(h * IMAGE_MAX_ASPECT)
        left = (w - new_w) // 2
        im = im.crop((left, 0, left + new_w, h))
    elif h / w > IMAGE_MAX_ASPECT:
        new_h = int(w * IMAGE_MAX_ASPECT)
        top = (h - new_h) // 2
        im = im.crop((0, top, w, top + new_h))

    im.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
    dest.parent.mkdir(parents=True, exist_ok=True)
    im.save(dest, "JPEG", quality=88, optimize=True)
    return dest


async def store_image(bot, file_id: str, target_dir: Path | None = None) -> str:
    """عکس تلگرام را دانلود، استاندارد می‌کند و روی دیسک ذخیره می‌کند. مسیر JPEG نهایی را برمی‌گرداند."""
    import tempfile

    target = Path(target_dir) if target_dir else image_dir()
    target.mkdir(parents=True, exist_ok=True)
    tg_file = await bot.get_file(file_id)
    size = getattr(tg_file, "file_size", None)
    if size and size > IMAGE_UPLOAD_MAX_BYTES:
        raise ImageError(f"حجم عکس بیشتر از ۱۰ مگابایت است. {IMAGE_SIZE_HINT}")
    with tempfile.TemporaryDirectory(prefix="img_") as tmp:
        raw_path = Path(tmp) / "raw"
        await bot.download_file(tg_file.file_path, destination=raw_path)
        dest = target / f"{uuid.uuid4().hex}.jpg"
        normalize_image(raw_path, dest)
    return str(dest)


async def add_digital_product(
    name: str,
    price_usdt: str,
    file_path: str,
    description: str = "",
    version: str | None = None,
    license_text: str | None = None,
    storage_dir: str = DEFAULT_STORAGE_DIR,
    image_file_id: str | None = None,
    image_path: str | None = None,
    tags: str | None = None,
    category_id: int | None = None,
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
    readme_content = extract_readme_text(src)  # best-effort: نبود راهنما جلوی ثبت محصول را نمی‌گیرد

    key = f"{uuid.uuid4().hex}{src.suffix.lower() if src.suffix else '.bin'}"
    r2_key: str | None = None
    if size > storage.MAX_TELEGRAM_UPLOAD:
        if not storage.r2_configured():
            raise PaymentError(
                "فایل بزرگ‌تر از ۵۰ مگابایت است؛ برای ارسال باید Cloudflare R2 تنظیم شود"
            )
        await asyncio.to_thread(storage.upload_file, str(src), key)  # آپلود بزرگ روی thread، نه روی event loop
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
            readme_content=readme_content,
        )
        s.add(product)
        await s.flush()
        return product


README_NAMES = {"readme.txt", "readme.md", "readme", "راهنما.txt", "راهنما.md"}
README_MAX_BYTES = 50 * 1024


def extract_readme_text(src: Path) -> str | None:
    """متن راهنمای داخل ZIP (README در ریشه یا یک سطح پایین‌تر)، حداکثر ~۵۰KB؛ وگرنه None.

    فقط برای نمایش در پیام تحویل و کانتکست AI محصول خوانده می‌شود؛ فایل تازه‌ای روی دیسک ساخته نمی‌شود.
    """
    try:
        if not zipfile.is_zipfile(src):
            return None
        with zipfile.ZipFile(src) as zf:
            candidates = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = Path(info.filename).parts
                if len(parts) > 2:
                    continue
                if parts[-1].lower() in README_NAMES:
                    candidates.append((len(parts), info))
            if not candidates:
                return None
            candidates.sort(key=lambda item: item[0])
            info = candidates[0][1]
            if info.file_size > README_MAX_BYTES:
                return None
            raw = zf.read(info.filename, pwd=None)[:README_MAX_BYTES]
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    return text or None


def effective_price_micro(product: Product) -> int:
    """قیمت قابل پرداخت: قیمت تخفیفی اگر باشد، وگرنه قیمت اصلی."""
    return product.sale_price_usdt_micro or product.price_usdt_micro
