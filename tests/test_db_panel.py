"""پنل مالک ← دیتابیس و فضا: باقی‌مانده از ۵۰۰MB، دانلود/بازیابی امن (فقط روی دیتابیس خالی)."""
import io
import json
import shutil
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backup as backup_mod
import database
import retention
from database import AiUsage, Product
from handlers import keyboards as kb
from handlers import panel

OWNER = 555020


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dbpanel.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await database.init_db()
    yield factory
    await engine.dispose()


def _state():
    st = MagicMock()
    st.clear = AsyncMock()
    st.set_state = AsyncMock()
    return st


def _cb(data: str, user_id: int = OWNER):
    cb = MagicMock()
    cb.data = data
    cb.from_user = SimpleNamespace(id=user_id)
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.message = MagicMock()
    cb.message.answer = AsyncMock()
    return cb


def _make_files(root: Path) -> tuple[Path, Path]:
    products = root / "products"
    images = root / "images"
    products.mkdir(parents=True)
    images.mkdir(parents=True)
    (products / "a.zip").write_bytes(b"x" * 1_000_000)
    (products / "b.zip").write_bytes(b"x" * 500_000)
    (products / "retention-events-1.jsonl.gz").write_bytes(b"x" * 100_000)
    (products / "retention-events-1.jsonl.gz.manifest.json").write_bytes(b"x" * 1_000)
    (images / "b.jpg").write_bytes(b"x" * 200_000)
    (root / "other.bin").write_bytes(b"x" * 50_000)
    return products, images


async def _fake_growth(db_bytes: int):
    async def fake():
        return {"at": 1, "total_bytes": db_bytes, "tables": {"products": 2}}
    return fake


# ---------- گزارش فضا ----------

async def test_storage_report_breakdown_and_remaining(tmp_path, monkeypatch):
    products, images = _make_files(tmp_path / "data")
    monkeypatch.setattr(retention, "growth_report", await _fake_growth(123_000_000))

    rep = await retention.storage_report(storage_dir=products, image_dir=images, quota_mb=500)

    assert rep["products_bytes"] == 1_601_000
    assert rep["images_bytes"] == 200_000
    assert rep["archives_bytes"] == 101_000 and rep["archives_count"] == 2
    assert rep["other_bytes"] == 50_000
    assert rep["files_used_bytes"] == 1_851_000
    assert rep["db_remaining_bytes"] == 377_000_000
    assert rep["files_remaining_bytes"] == 500_000_000 - 1_851_000
    assert rep["quota_mb"] == 500


async def test_storage_report_remaining_never_negative(tmp_path, monkeypatch):
    products, images = _make_files(tmp_path / "data")
    monkeypatch.setattr(retention, "growth_report", await _fake_growth(600_000_000))

    rep = await retention.storage_report(storage_dir=products, image_dir=images, quota_mb=500)
    assert rep["db_remaining_bytes"] == 0


def test_storage_render_and_keyboards():
    rep = {
        "quota_mb": 500, "quota_bytes": 500_000_000,
        "db_bytes": 123_000_000, "db_remaining_bytes": 377_000_000,
        "files_used_bytes": 1_851_000, "files_remaining_bytes": 498_149_000,
        "products_bytes": 1_601_000, "products_count": 2,
        "images_bytes": 200_000, "images_count": 1,
        "archives_bytes": 101_000, "archives_count": 2, "other_bytes": 50_000,
        "fs_total_bytes": 500_000_000, "fs_free_bytes": 498_149_000,
        "tables": {"products": 2},
    }
    text = panel._render_storage_text(rep)
    assert "باقی‌مانده" in text and "500MB" in text and "123.00 MB" in text
    callbacks = [b.callback_data for row in panel._db_keyboard().inline_keyboard for b in row]
    for expected in ("db:full", "db:only", "db:restore", "db:help", "db:refresh", "panel:home"):
        assert expected in callbacks
    panel_texts = [b.text for r in kb.panel_keyboard().keyboard for b in r]
    assert kb.BTN_DATABASE in panel_texts


async def test_open_panel_always_shows_remaining(db, monkeypatch):
    rep = {
        "quota_mb": 500, "quota_bytes": 500_000_000,
        "db_bytes": 10_000_000, "db_remaining_bytes": 490_000_000,
        "files_used_bytes": 20_000_000, "files_remaining_bytes": 480_000_000,
    }
    monkeypatch.setattr(panel, "storage_report", AsyncMock(return_value=rep))
    message = MagicMock()
    message.from_user = SimpleNamespace(id=OWNER)
    message.answer = AsyncMock()
    await panel.open_panel(message, _state())
    text = message.answer.await_args.args[0]
    assert "پنل مدیریت" in text and "باقی‌مانده" in text


# ---------- محافظ بازیابی ----------

async def test_database_has_any_data(db):
    assert await backup_mod.database_has_any_data() is False
    async with db() as s:
        s.add(AiUsage(user_id=1, day=1, calls=1))
        await s.commit()
    assert await backup_mod.database_has_any_data() is True


def _write_arc(path: Path, payload: dict, files: dict[str, bytes] | None = None):
    with tarfile.open(path, "w:gz") as tar:
        data = json.dumps(payload).encode()
        info = tarfile.TarInfo("db.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        for name, content in (files or {}).items():
            inf = tarfile.TarInfo(name)
            inf.size = len(content)
            tar.addfile(inf, io.BytesIO(content))


def test_missing_backup_files_blocks_incomplete_archive(tmp_path):
    store, images = tmp_path / "products", tmp_path / "images"
    store.mkdir(); images.mkdir()
    payload = {"tables": {
        "products": [{"file_path": "/data/products/a.zip", "image_path": "/data/images/b.jpg"}],
        "product_images": [{"image_path": "/data/images/c.jpg"}],
    }}
    arc = tmp_path / "db-only.tar.gz"
    _write_arc(arc, payload)
    assert len(backup_mod.missing_backup_files(arc, storage_dir=store, image_dir=images)) == 3

    (store / "a.zip").write_bytes(b"x")
    (images / "b.jpg").write_bytes(b"x")
    missing = backup_mod.missing_backup_files(arc, storage_dir=store, image_dir=images)
    assert missing == ["files/images/c.jpg"]

    _write_arc(arc, payload, {"files/products/a.zip": b"x", "files/images/b.jpg": b"x",
                               "files/images/c.jpg": b"x"})
    empty_store, empty_images = tmp_path / "p2", tmp_path / "i2"
    empty_store.mkdir(); empty_images.mkdir()
    assert backup_mod.missing_backup_files(arc, storage_dir=empty_store, image_dir=empty_images) == []


async def test_restore_callback_blocked_when_db_not_empty(db):
    async with db() as s:
        s.add(AiUsage(user_id=1, day=1, calls=1))
        await s.commit()
    cb = _cb("db:restore")
    state = _state()
    await panel.db_action(cb, state)
    text = cb.message.answer.await_args.args[0]
    assert "متوقف شد" in text and "خالی نیست" in text
    state.set_state.assert_not_called()


async def test_db_callback_denied_for_non_owner(db):
    cb = _cb("db:refresh", user_id=999999)
    await panel.db_action(cb, _state())
    cb.answer.assert_awaited()
    cb.message.answer.assert_not_called()


async def test_full_backup_button_calls_backup(db, monkeypatch):
    fake = AsyncMock(return_value={"sent": True, "parts": 3, "missing": []})
    monkeypatch.setattr(panel, "run_backup_once", fake)
    cb = _cb("db:full")
    await panel.db_action(cb, _state())
    assert fake.await_args.kwargs["include_files"] is True
    assert "ارسال شد" in cb.message.answer.await_args.args[0]


# ---------- بازیابی از فایل ارسالی (مسیر پنل) ----------

async def _source_backup(db, tmp_path: Path, *, include_files: bool, encrypt: bool) -> Path:
    store = tmp_path / "src_products"
    images = tmp_path / "src_images"
    store.mkdir(exist_ok=True); images.mkdir(exist_ok=True)
    (store / "a.zip").write_bytes(b"ZIP-CONTENT")
    (images / "b.jpg").write_bytes(b"IMG-CONTENT")
    async with db() as s:
        s.add(Product(name="محصول تست", price=5.0, product_type="digital",
                      file_path=str(store / "a.zip"), file_size=11,
                      image_path=str(images / "b.jpg")))
        await s.commit()
    dbj = tmp_path / "db.json"
    await backup_mod.dump_database(dbj)
    arc = tmp_path / ("full.tar.gz" if include_files else "dbonly.tar.gz")
    backup_mod.build_archive(dbj, arc, store, images, include_files)
    if not encrypt:
        return arc
    key = Fernet.generate_key()
    enc = tmp_path / "full.tar.gz.enc"
    backup_mod.encrypt_file(arc, enc, key)
    return enc


async def _fresh_db(tmp_path: Path, monkeypatch, tag: str) -> tuple[Path, Path]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / f'fresh-{tag}.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    store = tmp_path / f"dst_products_{tag}"
    images = tmp_path / f"dst_images_{tag}"
    store.mkdir(exist_ok=True); images.mkdir(exist_ok=True)
    monkeypatch.setattr(backup_mod.catalog, "DEFAULT_STORAGE_DIR", str(store))
    monkeypatch.setenv("IMAGE_STORAGE_DIR", str(images))
    return store, images


def _upload_message(file_path: Path, file_name: str, user_id: int = OWNER):
    message = MagicMock()
    message.from_user = SimpleNamespace(id=user_id)
    message.answer = AsyncMock()
    doc = SimpleNamespace(file_name=file_name, file_size=file_path.stat().st_size)

    async def fake_download(file, destination=None):
        shutil.copy2(file_path, destination)

    message.bot = MagicMock()
    message.bot.download = AsyncMock(side_effect=fake_download)
    message.document = doc
    return message


async def test_panel_restore_encrypted_full_backup(db, tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", key)
    # بک‌آپ با کلیدی که سرور در تست می‌خواند ساخته می‌شود (همان کلید env)
    store = tmp_path / "src_products"; images = tmp_path / "src_images"
    store.mkdir(); images.mkdir()
    (store / "a.zip").write_bytes(b"ZIP-CONTENT")
    (images / "b.jpg").write_bytes(b"IMG-CONTENT")
    async with db() as s:
        s.add(Product(name="محصول تست", price=5.0, product_type="digital",
                      file_path=str(store / "a.zip"), file_size=11,
                      image_path=str(images / "b.jpg")))
        await s.commit()
    dbj = tmp_path / "db.json"
    await backup_mod.dump_database(dbj)
    arc = tmp_path / "full.tar.gz"
    backup_mod.build_archive(dbj, arc, store, images, True)
    enc = tmp_path / "full.tar.gz.enc"
    backup_mod.encrypt_file(arc, enc, key.encode())

    dst_store, _dst_images = await _fresh_db(tmp_path, monkeypatch, "enc")
    message = _upload_message(enc, "full.tar.gz.enc")
    await panel.receive_db_restore_file(message, _state())

    text = message.answer.await_args.args[0]
    assert "بازیابی انجام شد" in text
    assert (dst_store / "a.zip").read_bytes() == b"ZIP-CONTENT"
    async with database.async_session() as s:
        count = (await s.execute(select(func.count()).select_from(Product))).scalar_one()
    assert count == 1
    await database.engine.dispose()


async def test_panel_restore_db_only_without_files_aborts(db, tmp_path, monkeypatch):
    arc = await _source_backup(db, tmp_path, include_files=False, encrypt=False)
    await _fresh_db(tmp_path, monkeypatch, "dbonly")
    message = _upload_message(arc, "dbonly.tar.gz")
    await panel.receive_db_restore_file(message, _state())

    text = message.answer.await_args.args[0]
    assert "متوقف شد" in text
    assert await backup_mod.database_has_any_data() is False  # هیچ داده‌ای ناقص وارد نشد
    await database.engine.dispose()
