"""بک‌آپ: دیتابیس ساعتی + فایل‌های محصول هفتگی (از فاز ۲).

دیتابیس متغیر است و هر ساعت بک‌آپ می‌شود؛ فایل‌های زیپ و عکس‌ها روی Volume
ثابت می‌مانند و تکرار ساعتی‌شان ترافیک چند ترابایتی تلگرام تولید می‌کرد.
حلقه‌ی خودکار هر BACKUP_INTERVAL_SECONDS (پیش‌فرض ۳۶۰۰) بک‌آپ دیتابیس می‌گیرد
و هر BACKUP_FULL_INTERVAL_SECONDS (پیش‌فرض ۷ روز) یک بک‌آپ کامل (دیتابیس +
همه فایل‌ها) می‌گیرد. فرمان دستی /backup همچنان بک‌آپ کامل می‌گیرد.
همه‌ی آرشیوها manifest.json دارند (فهرست فایل‌ها؛ در بک‌آپ کامل با SHA-256)
و هش SHA-256 فایل رمزشده روی کپشن تکه‌ی آخر چاپ می‌شود تا کامل‌رسیدن تکه‌ها
قابل بررسی باشد. فایل‌های بزرگ‌تر از PART_BYTES به چند تکه تقسیم می‌شوند.

تنظیمات، توکن‌ها و .env عمداً در بک‌آپ نیستند (در Railway Variables نگه‌داری می‌شوند).
بازیابی: python backup.py restore <فایل_بک‌آپ.tar.gz>   (روی دیتابیس خالی)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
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
from payments.health import read_status, record_beat
from timeutil import SHOP_TZ, now_ts

log = logging.getLogger("backup")

PART_BYTES = 45 * 1024 * 1024
DEFAULT_INTERVAL = 3600
FIRST_RUN_DELAY = 60
FULL_DEFAULT_INTERVAL = 7 * 86_400   # بک‌آپ کامل با فایل‌ها: هر ۷ روز
DB_HEARTBEAT = "backup_db"           # نام رکورد ضربان آخرین بک‌آپ دیتابیس در WorkerHeartbeat
FULL_HEARTBEAT = "backup_full"       # نام رکورد ضربان آخرین بک‌آپ کامل (زمان‌بندی در حلقه)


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


def _sha256_of(path: Path) -> str:
    """هش SHA-256 جریانی (بدون بارکردن کل فایل در حافظه)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(product_dir: Path, image_dir: Path, include_hashes: bool) -> dict:
    """فهرست فایل‌های محصول و عکس: مسیر داخل آرشیو، حجم و زمان تغییر.

    با include_hashes، هش SHA-256 هر فایل هم حساب می‌شود (فقط در بک‌آپ کامل،
    که فایل‌ها anyway خوانده می‌شوند؛ در بک‌آپ ساعتی دیتابیس فقط stat گرفته می‌شود).
    """
    files: list[dict] = []
    for folder, arc_prefix in ((product_dir, "files/products"), (image_dir, "files/images")):
        if not folder.exists():
            continue
        for f in sorted(folder.iterdir()):
            if not f.is_file():
                continue
            st = f.stat()
            entry: dict = {
                "path": f"{arc_prefix}/{f.name}",
                "size": st.st_size,
                "mtime": int(st.st_mtime),
            }
            if include_hashes:
                entry["sha256"] = _sha256_of(f)
            files.append(entry)
    return {
        "format": 1,
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
        "include_hashes": include_hashes,
        "files": files,
    }


def _build_archive_impl(db_json: Path, out_path: Path, product_dir: Path, image_dir: Path,
                        include_files: bool) -> tuple[list[str], int]:
    payload = json.loads(db_json.read_text(encoding="utf-8"))
    missing: list[str] = []
    for prod in payload["tables"].get("products", []):
        if prod.get("file_path") and not Path(prod["file_path"]).exists():
            missing.append(f"{prod.get('name', '?')} (زیپ)")
        # عکسِ فقط‌با-شناسه‌ی تلگرام در بک‌آپ دیتابیس «گمشده» نیست: از همان شناسه قابل بازیابی است.
        if include_files and prod.get("image_file_id") and not (
                prod.get("image_path") and Path(prod["image_path"]).exists()):
            missing.append(f"{prod.get('name', '?')} (عکس)")

    manifest = build_manifest(product_dir, image_dir, include_hashes=include_files)
    manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    info = tarfile.TarInfo("manifest.json")
    info.size = len(manifest_bytes)
    info.mtime = int(dt.datetime.now(dt.UTC).timestamp())

    with tarfile.open(out_path, "w:gz") as tar:
        tar.add(db_json, arcname="db.json")
        tar.addfile(info, io.BytesIO(manifest_bytes))
        if include_files:
            for folder, arc_prefix in ((product_dir, "files/products"), (image_dir, "files/images")):
                if folder.exists():
                    for f in sorted(folder.iterdir()):
                        if f.is_file():
                            tar.add(f, arcname=f"{arc_prefix}/{f.name}")
    return missing, len(manifest["files"])


def build_archive(db_json: Path, out_path: Path,
                  product_dir: Path | None = None, image_dir: Path | None = None,
                  include_files: bool = True) -> list[str]:
    """tar.gz شامل db.json و manifest.json؛ با include_files همه‌ی فایل‌های محصول و عکس هم.

    برمی‌گرداند: نام محصول‌هایی که فایل زیپ (و در حالت کامل، عکسشان) روی دیسک نبود.
    """
    missing, _count = _build_archive_impl(
        db_json, out_path, product_dir or _product_dir(), image_dir or _image_dir(), include_files)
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


async def run_backup_once(bot: Bot, owner_id: int, include_files: bool = True) -> dict:
    """یک بک‌آپ می‌سازد، رمز می‌کند و برای مالک می‌فرستد.

    include_files=True یعنی بک‌آپ کامل (دیتابیس + همه فایل‌ها)؛ False یعنی فقط
    دیتابیس + manifest فایل‌ها. پیش‌فرض کامل است تا فرمان دستی /backup و
    رفتار قبلی تغییر نکند؛ حلقه‌ی خودکار صریحاً حالت را انتخاب می‌کند.
    """
    kind = "full" if include_files else "db"
    stamp = dt.datetime.now(SHOP_TZ).strftime("%Y%m%d-%H%M")
    tmp = Path(tempfile.mkdtemp(prefix="backup_"))
    try:
        # در بک‌آپ دیتابیس نیازی به دانلود عکس‌ها نیست: شناسه‌ی تلگرامشان در خود DB هست.
        image_failed = await ensure_product_images(bot) if include_files else []
        counts = await dump_database(tmp / "db.json")
        name = f"shop-backup-{stamp}.tar.gz" if include_files else f"shop-backup-db-{stamp}.tar.gz"
        archive = tmp / name
        # کارهای سنگین روی دیسک (فشرده‌سازی، هش و تکه‌کردن) خارج از event loop اجرا می‌شوند
        missing, manifest_files = await asyncio.to_thread(
            _build_archive_impl, tmp / "db.json", archive, _product_dir(), _image_dir(), include_files)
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
            return {"parts": 0, "counts": counts, "missing": missing, "sent": False,
                    "kind": kind, "sha256": None, "bytes": 0, "manifest_files": manifest_files}

        encrypted = tmp / f"{archive.name}.enc"
        await asyncio.to_thread(encrypt_file, archive, encrypted, key)
        archive = encrypted
        sha256 = await asyncio.to_thread(_sha256_of, archive)
        total_bytes = archive.stat().st_size
        parts = await asyncio.to_thread(split_file, archive)
        for i, part in enumerate(parts, 1):
            caption = f"💾 بک‌آپ کامل {stamp} (UTC)" if include_files else f"💾 بک‌آپ دیتابیس {stamp} (UTC)"
            if len(parts) > 1:
                caption += f"\nتکه {i} از {len(parts)} — برای بازیابی همه را کنار هم بگذار و با cat به هم بچسبان."
            if i == 1:
                caption += "\nرکوردها: " + ", ".join(f"{k}={v}" for k, v in counts.items())
                caption += f"\nفایل‌های فهرست‌شده در manifest: {manifest_files}"
                if missing:
                    caption += f"\n⚠️ مشکل: {', '.join(missing)[:500]}"
            if i == len(parts):
                caption += ("\nSHA-256 فایل رمزشده (پس از چسباندن همه تکه‌ها باید همین باشد):\n"
                            f"{sha256}")
            await bot.send_document(chat_id=owner_id, document=FSInputFile(part), caption=caption[:1024])
        log.info("backup sent: %s (%d part(s), kind=%s)", archive.name, len(parts), kind)
        return {"parts": len(parts), "counts": counts, "missing": missing, "sent": True,
                "kind": kind, "sha256": sha256, "bytes": total_bytes,
                "manifest_files": manifest_files}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _full_backup_due(last_full_ok: int | None, now: int, interval: int) -> bool:
    """بک‌آپ کامل وقتی لازم است که هیچ‌وقت گرفته نشده یا از آخرین اجرای موفقش گذشته باشد."""
    return last_full_ok is None or now - last_full_ok >= interval


async def _last_full_ok() -> int | None:
    """زمان آخرین بک‌آپ کامل موفق از جدول ضربان؛ خطای خواندن = «نامعلوم» (ارزش None)."""
    return (await read_status(now_ts(), name=FULL_HEARTBEAT)).last_ok


async def _record_backup_beat(name: str, error: str | None = None) -> None:
    """ثبت ضربان best-effort: خرابی ثبت نباید بک‌آپ ارسال‌شده را «ناموفق» جلوه دهد."""
    try:
        await record_beat(now_ts(), error=error, name=name)
    except Exception:
        log.exception("could not record backup beat (%s)", name)


async def run_backup_loop(bot: Bot, owner_id: int | None, interval: int | None = None) -> None:
    if owner_id is None:
        log.warning("بک‌آپ خودکار غیرفعال است: OWNER_TELEGRAM_ID تنظیم نشده")
        return
    every = interval or int(os.getenv("BACKUP_INTERVAL_SECONDS", DEFAULT_INTERVAL))
    full_every = int(os.getenv("BACKUP_FULL_INTERVAL_SECONDS", FULL_DEFAULT_INTERVAL))
    await asyncio.sleep(FIRST_RUN_DELAY)
    while True:
        include_files = True   # پیش‌فرض امن اگر وضعیت خوانده نشود: کامل بگیر
        beat_name = FULL_HEARTBEAT
        try:
            include_files = _full_backup_due(await _last_full_ok(), now_ts(), full_every)
            beat_name = FULL_HEARTBEAT if include_files else DB_HEARTBEAT
            result = await run_backup_once(bot, owner_id, include_files=include_files)
            if result.get("sent"):
                await _record_backup_beat(beat_name)
                if include_files:
                    await _record_backup_beat(DB_HEARTBEAT)
            else:
                await _record_backup_beat(beat_name, error="backup not sent (encryption key?)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("backup failed")
            await _record_backup_beat(beat_name, error=str(exc))
            try:
                await bot.send_message(owner_id, f"⚠️ بک‌آپ ناموفق بود: {exc}")
            except Exception:
                log.exception("could not notify owner about backup failure")
        await asyncio.sleep(every)


# ---------- بازیابی ----------

async def database_has_any_data() -> bool:
    """True اگر هر جدولی دست‌کم یک ردیف داشته باشد (بازیابی فقط روی دیتابیس خالی امن است)."""
    async with database.async_session() as s:
        for table in Base.metadata.sorted_tables:
            if (await s.execute(select(table).limit(1))).first() is not None:
                return True
    return False


def missing_backup_files(archive: Path, storage_dir: Path | None = None,
                         image_dir: Path | None = None) -> list[str]:
    """فایل‌های ارجاع‌شده در db.json که نه در آرشیو هستند و نه روی Volume مقصد.

    بازیابیِ بک‌آپ فقط-دیتابیس روی Volume خالی، محصولات را با file_path=None برمی‌گرداند؛
    پنل مالک قبل از بازیابی با این چک جلوی گم‌شدن حتی یک فایل را می‌گیرد.
    """
    storage_dir = storage_dir or _product_dir()
    image_dir = image_dir or _image_dir()
    with tarfile.open(archive, "r:gz") as tar:
        names = {n.lstrip("./") for n in tar.getnames()}
        member = tar.extractfile("db.json")
        if member is None:
            raise ValueError("db.json در آرشیو نیست؛ این فایل بک‌آپ نیست")
        payload = json.loads(member.read().decode("utf-8"))
    tables = payload.get("tables") or {}
    missing: list[str] = []

    def _check(old_path: str | None, arc_prefix: str, dest_dir: Path) -> None:
        if not old_path:
            return
        name = Path(old_path).name
        if f"{arc_prefix}/{name}" not in names and not (dest_dir / name).exists():
            missing.append(f"{arc_prefix}/{name}")

    for prod in tables.get("products", []):
        _check(prod.get("file_path"), "files/products", storage_dir)
        _check(prod.get("image_path"), "files/images", image_dir)
    for img in tables.get("product_images", []):
        _check(img.get("image_path"), "files/images", image_dir)
    return missing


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
    """فایل را از آرشیو به پوشه‌ی مقصد برمی‌گرداند و مسیر جدید را می‌دهد.

    در بک‌آپ دیتابیس فایل‌ها داخل آرشیو نیستند؛ اگر فایل در مقصد (Volume زنده)
    از قبل باشد، همان مسیر نگه داشته می‌شود. فقط وقتی واقعاً نیست: None.
    """
    if not old_path:
        return None
    name = Path(old_path).name
    src = tmp / arc_folder / name
    dst = target_dir / name
    if not src.exists():
        return str(dst) if dst.exists() else None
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
