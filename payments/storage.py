"""ذخیره‌سازی فایل‌های دیجیتال: Cloudflare R2 (S3-compatible) با لینک امضاشده‌ی موقت.

- حداکثر عمر لینک ۳۰۰ ثانیه است و در کد اجباری شده است.
- فایل‌های کوچک‌تر از محدودیت تلگرام مستقیم از سرور بات فرستاده می‌شوند؛
  فایل‌های بزرگ‌تر فقط با لینک موقت R2 تحویل داده می‌شوند.
"""
from __future__ import annotations

import os
import re

# ۵۰٬۰۰۰٬۰۰۰ بایت (۵۰MB ده‌دهیِ مستندات تلگرام). سقف عمداً محافظه‌کارانه است:
# فایل مرزی (۵۰٫۰ تا ۵۲٫۴MB) به‌جای ردشدن در تلگرام هنگام تحویل، از مسیر R2 می‌رود
# و نبود R2 هنگام ثبت محصول همان‌جا با خطای روشن اعلام می‌شود.
MAX_TELEGRAM_UPLOAD = 50_000_000
PRESIGN_MAX_SECS = 300

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/]{0,254}$")


class StorageError(RuntimeError):
    pass


def r2_settings() -> dict | None:
    keys = {
        "account_id": os.getenv("R2_ACCOUNT_ID", "").strip(),
        "bucket": os.getenv("R2_BUCKET", "").strip(),
        "access_key_id": os.getenv("R2_ACCESS_KEY_ID", "").strip(),
        "secret_access_key": os.getenv("R2_SECRET_ACCESS_KEY", "").strip(),
    }
    return keys if all(keys.values()) else None


def r2_configured() -> bool:
    return r2_settings() is not None


def _validate_key(key: str) -> None:
    if not key or ".." in key or not _KEY_RE.match(key):
        raise StorageError(f"کلید فایل نامعتبر است: {key!r}")


def _client(settings: dict):
    import boto3  # وابستگی اختیاری: فقط وقتی R2 تنظیم شده باشد

    return boto3.client(
        "s3",
        endpoint_url=f"https://{settings['account_id']}.r2.cloudflarestorage.com",
        aws_access_key_id=settings["access_key_id"],
        aws_secret_access_key=settings["secret_access_key"],
        region_name="auto",
    )


def upload_file(local_path: str, key: str) -> None:
    settings = r2_settings()
    if settings is None:
        raise StorageError("R2 تنظیم نشده است")
    _validate_key(key)
    _client(settings).upload_file(local_path, settings["bucket"], key)


def presign_get(key: str, expires_in: int = PRESIGN_MAX_SECS) -> str:
    settings = r2_settings()
    if settings is None:
        raise StorageError("R2 تنظیم نشده است")
    _validate_key(key)
    ttl = min(max(1, int(expires_in)), PRESIGN_MAX_SECS)
    return _client(settings).generate_presigned_url(
        "get_object",
        Params={"Bucket": settings["bucket"], "Key": key},
        ExpiresIn=ttl,
    )
