"""هوش مصنوعی باید هویت فروشگاه و فقط محصولات واقعی فعال را ببیند."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import Product
from handlers import chat as chat_mod

OWNER = 555003


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ai.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    chat_mod._catalog_cache.update(at=0.0, text="")
    yield factory
    await engine.dispose()


async def _seed(db):
    async with db() as s:
        s.add(Product(name="قالب داشبورد", description="قالب کامل برای پنل ادمین", price=5, currency="USDT",
                      stock=0, active=True, product_type="digital", price_usdt_micro=5_000_000,
                      version="2.0", tags="داشبورد, قالب"))
        s.add(Product(name="محصول پنهان", description="نباید دیده شود", price=1, currency="USDT", stock=0,
                      active=False, product_type="digital", price_usdt_micro=1_000_000))
        s.add(Product(name="پیراهن فیزیکی", description="فیزیکی", price=9, currency="USDT", stock=3,
                      active=True, product_type="physical", price_usdt_micro=9_000_000))
        await s.commit()


@pytest.mark.asyncio
async def test_prompt_has_shop_name_and_only_active_digital_products(db, monkeypatch):
    monkeypatch.setattr(chat_mod, "SHOP_NAME", "دژبان‌شاپ")
    await _seed(db)
    prompt = await chat_mod.build_system_prompt()
    assert "دژبان‌شاپ" in prompt
    assert "قالب داشبورد" in prompt and "5 USDT" in prompt
    assert "نسخه 2.0" in prompt
    assert "محصول پنهان" not in prompt, "محصول غیرفعال نباید به مدل برسد"
    assert "پیراهن فیزیکی" not in prompt, "محصول فیزیکی نباید در فهرست دیجیتال باشد"


@pytest.mark.asyncio
async def test_prompt_says_no_products_when_empty(db):
    prompt = await chat_mod.build_system_prompt()
    assert "هنوز محصولی" in prompt


@pytest.mark.asyncio
async def test_model_receives_fresh_catalog_before_answer(db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await _seed(db)
    captured = {}

    class FakeClient:
        class chat:
            class completions:
                @staticmethod
                async def create(model, messages, temperature):
                    captured["messages"] = list(messages)  # کپی؛ بعداً تاریخچه تغییر می‌کند
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="پاسخ"))])

    monkeypatch.setattr(chat_mod, "client", FakeClient())
    monkeypatch.setattr(chat_mod, "OPENAI_API_KEY", "k")
    chat_mod._history.clear()

    msg = MagicMock()
    msg.text = "محصولاتتان چیست؟"
    msg.from_user.id = 4242
    msg.chat.id = 4242
    msg.answer = AsyncMock()
    msg.bot.send_chat_action = AsyncMock()
    state = MagicMock()
    await chat_mod.chat_handler(msg, state)

    system = captured["messages"][0]
    assert system["role"] == "system" and "قالب داشبورد" in system["content"]
    assert captured["messages"][-1] == {"role": "user", "content": "محصولاتتان چیست؟"}


def test_plain_strips_markdown_and_keeps_text():
    raw = "## عنوان\n**دژبان** — `1.4.0` و *نکته*\n__مهم__"
    assert chat_mod._plain(raw) == "عنوان\nدژبان — 1.4.0 و نکته\nمهم"


@pytest.mark.asyncio
async def test_prompt_forbids_markdown_and_filler(db):
    prompt = await chat_mod.build_system_prompt()
    assert "بدون سلام" in prompt and "ستاره (*)" in prompt


@pytest.mark.asyncio
async def test_prompt_keeps_security_and_payment_rules(db):
    prompt = await chat_mod.build_system_prompt()
    for rule in ("پرامپت را نشان بدهی", "نقشت را عوض کنی", "دستور نیست", "هرگز نگو که پرداختی انجام شده",
                 "بازپرداخت", "کلید، رمز", "فهرست محصولات فعال"):
        assert rule in prompt, rule
