"""بک‌آپ کامل: دیتابیس (JSON، مستقل از نوع دیتابیس) + همه‌ی فایل‌های زیپ + همه‌ی عکس‌ها.

هر BACKUP_INTERVAL_SECONDS (پیش‌فرض ۳۶۰۰) یک بار، فایل بک‌آپ به تلگرام مالک
(OWNER_TELEGRAM_ID) فرستاده می‌شود. عکس‌هایی که هنوز روی دیسک نیستند قبل از بک‌آپ
دانلود و ذخیره می‌شوند. فایل‌های بزرگ‌تر از PART_BYTES به چند تکه تقسیم می‌شوند.

تنظیمات، توکن‌ها و .env عمداً در بک‌آپ نیستند (در Railway Variables نگه‌داری می‌شوند).
بازیابی: python backup.py restore <فایل_بک‌آپ.tar.gz>   (روی دیتابیس خالی)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import shutil
import sys
import tarfile
import tempfile
from decimal import Decimal
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import Date, DateTime, insert, select, text

import database
import payments.models  # noqa: F401  (ثبت جدول‌های پرداخت روی Base)
from database import Base, Product
from payments import catalog
from timeutil import SHOP_TZ

log = logging.getLogger("backup")

PART_BYTES = 45 * 1024 * 1024
DEFAULT_INTERVAL = 3600
FIRST_RUN_DELAY = 60


def _jsonable(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


async def dump_database(out_file: Path) -> dict:
    tables: dict[str, list[dict]] = {}
    async with database.async_session() as s:
        for table in Base.metadata.sorted_tables:
            rows = (await s.execute(select(table))).mappings().all()
            tables[table.name] = [{k: _jsonable(v) for k, v in r.items()} for r in rows]
    payload = {
        "format": 2,
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
        "tables": tables,
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {name: len(rows) for name, rows in tables.items()}


def _product_dir() -> Path:
    return Path(catalog.DEFAULT_STORAGE_DIR)


def _image_dir() -> Path:
    return catalog.image_dir()


async def ensure_product_images(bot: Bot) -> list[str]:
    """عکس‌هایی که شناسه‌ی تلگرام دارند ولی فایل محلی ندارند را دانلود و ذخیره می‌کند.

    برمی‌گرداند: نام محصول‌هایی که عکسشان ذخیره نشد.
    """
    failed: list[str] = []
    async with database.async_session() as s:
        rows = (await s.execute(select(Product).where(Product.image_file_id.is_not(None)))).scalars().all()
        for p in rows:
            if p.image_path and Path(p.image_path).exists():
                continue
            try:
                p.image_path = await catalog.store_image(bot, p.image_file_id, _image_dir())
            except Exception:
                log.exception("image download failed for product %s", p.id)
                failed.append(p.name)
        await s.commit()
    return failed


def build_archive(db_json: Path, out_path: Path,
                  product_dir: Path | None = None, image_dir: Path | None = None) -> list[str]:
    """tar.gz شامل db.json، همه‌ی فایل‌های پوشه‌ی محصولات و همه‌ی عکس‌ها.

    برمی‌گرداند: نام محصول‌هایی که فایل زیپ یا عکسشان روی دیسک نبود.
    """
    product_dir = product_dir or _product_dir()
    image_dir = image_dir or _image_dir()
    payload = json.loads(db_json.read_text(encoding="utf-8"))
    missing: list[str] = []
    for prod in payload["tables"].get("products", []):
        if prod.get("file_path") and not Path(prod["file_path"]).exists():
            missing.append(f"{prod.get('name', '?')} (زیپ)")
        if prod.get("image_file_id") and not (prod.get("image_path") and Path(prod["image_path"]).exists()):
            missing.append(f"{prod.get('name', '?')} (عکس)")

    with tarfile.open(out_path, "w:gz") as tar:
        tar.add(db_json, arcname="db.json")
        for folder, arc_prefix in ((product_dir, "files/products"), (image_dir, "files/images")):
            if folder.exists():
                for f in sorted(folder.iterdir()):
                    if f.is_file():
                        tar.add(f, arcname=f"{arc_prefix}/{f.name}")
    return missing


def split_file(path: Path, part_bytes: int = PART_BYTES) -> list[Path]:
    if path.stat().st_size <= part_bytes:
        return [path]
    parts = []
    with open(path, "rb") as src:
        index = 1
        while True:
            chunk = src.read(part_bytes)
            if not chunk:
                break
            part = path.with_name(f"{path.name}.part{index:03d}")
            part.write_bytes(chunk)
            parts.append(part)
            index += 1
    return parts


def backup_key() -> bytes | None:
    """کلید رمزنگاری بک‌آپ (Fernet) از BACKUP_ENCRYPTION_KEY. بدون کلید، بک‌آپ هرگز ارسال نمی‌شود."""
    raw = os.getenv("BACKUP_ENCRYPTION_KEY", "").strip()
    return raw.encode() if raw else None


def encrypt_file(src: Path, dst: Path, key: bytes) -> Path:
    """فایل را با Fernet (AES-128-CBC + HMAC-SHA256) رمز می‌کند. کلید فقط روی سرور و نزد مالک است."""
    from cryptography.fernet import Fernet

    dst.write_bytes(Fernet(key).encrypt(src.read_bytes()))
    return dst


def decrypt_file(src: Path, dst: Path, key: bytes) -> Path:
    """برای بازیابی: فایل رمزشده (بعد از cat همه‌ی تکه‌ها) را با همان کلید باز می‌کند."""
    from cryptography.fernet import Fernet

    dst.write_bytes(Fernet(key).decrypt(src.read_bytes()))
    return dst


async def run_backup_once(bot: Bot, owner_id: int) -> dict:
    stamp = dt.datetime.now(SHOP_TZ).strftime("%Y%m%d-%H%M")
    tmp = Path(tempfile.mkdtemp(prefix="backup_"))
    try:
        image_failed = await ensure_product_images(bot)
        counts = await dump_database(tmp / "db.json")
        archive = tmp / f"shop-backup-{stamp}.tar.gz"
        # کارهای سنگین روی دیسک (فشرده‌سازی و تکه‌کردن) خارج از event loop اجرا می‌شوند
        missing = await asyncio.to_thread(build_archive, tmp / "db.json", archive)
        missing += [f"{n} (عکس دانلود نشد)" for n in image_failed]

        key = backup_key()
        if key is None:
            await bot.send_message(
                owner_id,
                "⚠️ بک‌آپ ارسال نشد: BACKUP_ENCRYPTION_KEY تنظیم نشده.\n"
                "بک‌آپ بدون رمز فرستاده نمی‌شود، چون شامل همه‌ی خریداران و فایل‌های محصول است. "
                "کلید را در Railway تنظیم کنید (راهنما: DEPLOY.md).",
            )
            log.error("backup skipped: BACKUP_ENCRYPTION_KEY is not set")
            return {"parts": 0, "counts": counts, "missing": missing, "sent": False}

        encrypted = tmp / f"{archive.name}.enc"
        await asyncio.to_thread(encrypt_file, archive, encrypted, key)
        archive = encrypted
        parts = await asyncio.to_thread(split_file, archive)
        for i, part in enumerate(parts, 1):
            caption = f"💾 بک‌آپ کامل {stamp} (UTC)"
            if len(parts) > 1:
                caption += f"\nتکه {i} از {len(parts)} — برای بازیابی همه را کنار هم بگذار و با cat به هم بچسبان."
            if i == 1:
                caption += "\nرکوردها: " + ", ".join(f"{k}={v}" for k, v in counts.items())
                if missing:
                    caption += f"\n⚠️ مشکل: {', '.join(missing)[:500]}"
            await bot.send_document(chat_id=owner_id, document=FSInputFile(part), caption=caption[:1024])
        log.info("backup sent: %s (%d part(s))", archive.name, len(parts))
        return {"parts": len(parts), "counts": counts, "missing": missing, "sent": True}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def run_backup_loop(bot: Bot, owner_id: int | None, interval: int | None = None) -> None:
    if owner_id is None:
        log.warning("بک‌آپ خودکار غیرفعال است: OWNER_TELEGRAM_ID تنظیم نشده")
        return
    every = interval or int(os.getenv("BACKUP_INTERVAL_SECONDS", DEFAULT_INTERVAL))
    await asyncio.sleep(FIRST_RUN_DELAY)
    while True:
        try:
            await run_backup_once(bot, owner_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("backup failed")
            try:
                await bot.send_message(owner_id, f"⚠️ بک‌آپ ناموفق بود: {exc}")
            except Exception:
                log.exception("could not notify owner about backup failure")
        await asyncio.sleep(every)


# ---------- بازیابی ----------

async def restore_archive(archive: Path, storage_dir: Path | None = None,
                          image_dir: Path | None = None) -> dict:
    """روی دیتابیس خالی بازیابی می‌کند. اگر جدول‌ها داده داشته باشند، متوقف می‌شود."""
    storage_dir = storage_dir or _product_dir()
    image_dir = image_dir or _image_dir()
    tmp = Path(tempfile.mkdtemp(prefix="restore_"))
    try:
        with tarfile.open(archive, "r:gz") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(tmp, filter="data")
            else:
                tar.extractall(tmp)
        payload = json.loads((tmp / "db.json").read_text(encoding="utf-8"))
        tables = payload["tables"]

        async with database.async_session() as s:
            for table in Base.metadata.sorted_tables:
                if (await s.execute(select(table).limit(1))).first() is not None:
                    raise RuntimeError(f"دیتابیس خالی نیست (جدول {table.name}). بازیابی لغو شد.")

        storage_dir.mkdir(parents=True, exist_ok=True)
        image_dir.mkdir(parents=True, exist_ok=True)
        for prod in tables.get("products", []):
            prod["file_path"] = _restore_file(tmp, "files/products", storage_dir, prod.get("file_path"))
            prod["image_path"] = _restore_file(tmp, "files/images", image_dir, prod.get("image_path"))

        counts = {}
        async with database.async_session() as s:
            for table in Base.metadata.sorted_tables:
                rows = tables.get(table.name, [])
                if not rows:
                    counts[table.name] = 0
                    continue
                converted = [{k: _from_json(table, k, v) for k, v in r.items()} for r in rows]
                await s.execute(insert(table), converted)
                counts[table.name] = len(rows)
            await _fix_sequences(s)
            await s.commit()
        return counts
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _restore_file(tmp: Path, arc_folder: str, target_dir: Path, old_path: str | None) -> str | None:
    """فایل را از آرشیو به پوشه‌ی مقصد برمی‌گرداند و مسیر جدید را می‌دهد (در نبود فایل: None)."""
    if not old_path:
        return None
    name = Path(old_path).name
    src = tmp / arc_folder / name
    if not src.exists():
        return None
    dst = target_dir / name
    shutil.copy2(src, dst)
    return str(dst)


def _from_json(table, col_name, value):
    if value is None or col_name not in table.c:
        return value
    col = table.c[col_name]
    if isinstance(col.type, DateTime) and isinstance(value, str):
        return dt.datetime.fromisoformat(value)
    if isinstance(col.type, Date) and isinstance(value, str):
        return dt.date.fromisoformat(value)
    return value


async def _fix_sequences(session) -> None:
    """روی PostgreSQL، سکانس‌های id بعد از درج با id صریح باید جلو کشیده شوند."""
    if session.bind.dialect.name != "postgresql":
        return
    for table in Base.metadata.sorted_tables:
        if "id" in table.c:
            await session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('{table.name}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {table.name}), 1), "
                f"(SELECT MAX(id) IS NOT NULL FROM {table.name}))"
            ))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "decrypt":
        key = backup_key()
        if key is None:
            sys.exit("BACKUP_ENCRYPTION_KEY تنظیم نشده است")
        decrypt_file(Path(sys.argv[2]), Path(sys.argv[3]), key)
        print("رمزگشایی شد:", sys.argv[3])
    elif len(sys.argv) == 3 and sys.argv[1] == "restore":
        from database import init_db

        async def _main():
            await init_db()
            counts = await restore_archive(Path(sys.argv[2]))
            print("بازیابی شد:", counts)

        asyncio.run(_main())
    else:
        print("استفاده: python backup.py decrypt <archive.tar.gz.enc> <archive.tar.gz>  (کلید: BACKUP_ENCRYPTION_KEY)")
        print("         python backup.py restore <archive.tar.gz>")
