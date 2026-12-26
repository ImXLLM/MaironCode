"""فاز ۲ بک‌آپ: دیتابیس ساعتی (بدون فایل) + کامل هفتگی، manifest و هش تأیید."""
import hashlib
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backup as backup_mod
import database
from database import Product

OWNER = 555001
BACKUP_KEY = "p0MwkJbGzpT4bUzv7l_e1vzZ2l4q0dQvLG1_xq1mS6k="  # کلید Fernet فقط برای تست


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'b2.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    store = tmp_path / "products"
    images = tmp_path / "images"
    store.mkdir()
    images.mkdir()
    monkeypatch.setattr(backup_mod.catalog, "DEFAULT_STORAGE_DIR", str(store))
    monkeypatch.setenv("IMAGE_STORAGE_DIR", str(images))
    return store, images


async def _add_product(db, store: Path, images: Path,
                       zip_bytes: bytes = b"PK\x03\x04zip-bytes", img_bytes: bytes = b"\xff\xd8img",
                       image_file_id: str | None = None) -> int:
    (store / "a.zip").write_bytes(zip_bytes)
    (images / "b.jpg").write_bytes(img_bytes)
    async with db() as s:
        prod = Product(name="محصول تست", price=5.0, product_type="digital",
                       file_path=str(store / "a.zip"), file_size=len(zip_bytes),
                       image_path=str(images / "b.jpg") if image_file_id is None else None,
                       image_file_id=image_file_id)
        s.add(prod)
        await s.commit()
        return prod.id


def _tar_names(arc: Path) -> list[str]:
    with tarfile.open(arc, "r:gz") as tar:
        return tar.getnames()


def _manifest_in(arc: Path) -> dict:
    import io, json
    with tarfile.open(arc, "r:gz") as tar:
        return json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))


# ---------- manifest ----------

def test_build_manifest_hashes_only_when_requested(dirs):
    store, images = dirs
    (store / "a.zip").write_bytes(b"hello-zip")
    (images / "b.jpg").write_bytes(b"jpeg-bytes")

    plain = backup_mod.build_manifest(store, images, include_hashes=False)
    by_path = {f["path"]: f for f in plain["files"]}
    assert by_path["files/products/a.zip"]["size"] == len(b"hello-zip")
    assert "sha256" not in by_path["files/products/a.zip"]
    assert plain["include_hashes"] is False

    hashed = backup_mod.build_manifest(store, images, include_hashes=True)
    by_path = {f["path"]: f for f in hashed["files"]}
    assert by_path["files/products/a.zip"]["sha256"] == hashlib.sha256(b"hello-zip").hexdigest()
    assert by_path["files/images/b.jpg"]["sha256"] == hashlib.sha256(b"jpeg-bytes").hexdigest()


# ---------- build_archive دو حالته ----------

async def test_build_archive_db_only_has_manifest_but_no_files(db, dirs, tmp_path):
    store, images = dirs
    await _add_product(db, store, images)
    dbj = tmp_path / "db.json"
    await backup_mod.dump_database(dbj)
    arc = tmp_path / "db-only.tar.gz"
    assert backup_mod.build_archive(dbj, arc, include_files=False) == []
    names = _tar_names(arc)
    assert "db.json" in names and "manifest.json" in names
    assert not any(n.startswith("files/") for n in names)
    manifest = _manifest_in(arc)
    assert {f["path"] for f in manifest["files"]} == {"files/products/a.zip", "files/images/b.jpg"}
    assert all("sha256" not in f for f in manifest["files"])


async def test_build_archive_full_includes_files_and_hashes(db, dirs, tmp_path):
    store, images = dirs
    await _add_product(db, store, images)
    dbj = tmp_path / "db.json"
    await backup_mod.dump_database(dbj)
    arc = tmp_path / "full.tar.gz"
    assert backup_mod.build_archive(dbj, arc, include_files=True) == []
    names = _tar_names(arc)
    assert "files/products/a.zip" in names and "files/images/b.jpg" in names
    manifest = _manifest_in(arc)
    by_path = {f["path"]: f for f in manifest["files"]}
    assert by_path["files/products/a.zip"]["sha256"] == hashlib.sha256(b"PK\x03\x04zip-bytes").hexdigest()


# ---------- run_backup_once دیتابیس‌تنها ----------

async def test_run_backup_once_db_only_sends_archive_with_sha_caption(db, dirs, tmp_path, monkeypatch):
    store, images = dirs
    await _add_product(db, store, images)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", BACKUP_KEY)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))

    captured: dict = {}

    async def keep(chat_id, document, caption):
        captured["bytes"] = Path(document.path).read_bytes()
        captured["caption"] = caption

    bot = MagicMock()
    bot.send_document = AsyncMock(side_effect=keep)
    result = await backup_mod.run_backup_once(bot, OWNER, include_files=False)

    assert result["sent"] is True and result["kind"] == "db"
    assert result["manifest_files"] == 2
    assert result["sha256"] == hashlib.sha256(captured["bytes"]).hexdigest()
    assert result["sha256"] in captured["caption"]

    dec = backup_mod.decrypt_file(
        _write(tmp_path, "captured.enc", captured["bytes"]), tmp_path / "dec.tar.gz", BACKUP_KEY.encode())
    names = _tar_names(dec)
    assert "db.json" in names and "manifest.json" in names
    assert not any(n.startswith("files/") for n in names)


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


async def test_run_backup_once_db_only_skips_image_download(db, dirs, tmp_path, monkeypatch):
    store, images = dirs
    await _add_product(db, store, images, image_file_id="GONE-EXPIRED")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", BACKUP_KEY)
    bot = MagicMock()
    bot.get_file = AsyncMock(side_effect=AssertionError("نباید در بک‌آپ دیتابیس صدا شود"))
    bot.send_document = AsyncMock()
    result = await backup_mod.run_backup_once(bot, OWNER, include_files=False)
    bot.get_file.assert_not_awaited()
    assert result["sent"] is True
    assert not any("عکس" in m for m in result["missing"])


# ---------- زمان‌بندی کامل ----------

def test_full_backup_due_logic():
    week = 7 * 86_400
    assert backup_mod._full_backup_due(None, now=1_000_000, interval=week) is True
    assert backup_mod._full_backup_due(1_000_000, now=1_000_000 + week - 1, interval=week) is False
    assert backup_mod._full_backup_due(1_000_000, now=1_000_000 + week, interval=week) is True


# ---------- restore بک‌آپ دیتابیس روی Volume زنده ----------

async def test_restore_db_only_keeps_existing_volume_files(db, dirs, tmp_path, monkeypatch):
    store, images = dirs
    await _add_product(db, store, images)
    dbj = tmp_path / "db.json"
    await backup_mod.dump_database(dbj)
    arc = tmp_path / "db-only.tar.gz"
    backup_mod.build_archive(dbj, arc, include_files=False)

    # دیتابیس تازه + Volume قدیمی زنده (فایل‌ها سر جایشان هستند، با محتوای sentinel)
    eng2 = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restored.db'}")
    monkeypatch.setattr(database, "engine", eng2)
    monkeypatch.setattr(database, "async_session", async_sessionmaker(bind=eng2, expire_on_commit=False))
    await database.init_db()
    r_store, r_images = tmp_path / "r_store", tmp_path / "r_images"
    r_store.mkdir(); r_images.mkdir()
    (r_store / "a.zip").write_bytes(b"SENTINEL-ZIP")
    (r_images / "b.jpg").write_bytes(b"SENTINEL-IMG")

    counts = await backup_mod.restore_archive(arc, storage_dir=r_store, image_dir=r_images)
    assert counts["products"] == 1
    async with database.async_session() as s:
        prod = (await s.execute(select(Product))).scalars().one()
    assert prod.file_path == str(r_store / "a.zip")
    assert Path(prod.file_path).read_bytes() == b"SENTINEL-ZIP"
    assert prod.image_path == str(r_images / "b.jpg")
    await eng2.dispose()
