"""
تست زنده (end-to-end) گام ۱ — بدون نیاز به توکن واقعی.

چه چیزی تست می‌شود:
- اتصال هندلرها در main.dp (همان dispatcher واقعی)
- دستورات /start، /help، /clear
- جریان چت با مدل (با کلاینت OpenAI جعلی)
- فیلتر ~Command: دستورات نباید به مدل فرستاده شوند
- تاریخچه مکالمه (رشد و پاک‌سازی)
- تقسیم پیام‌های طولانی (_split)

اجرا:  python -m pytest -q
"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from aiogram import Dispatcher
from aiogram.test import BotTestEnvironment
from aiogram.types import Chat, Message, Update, User
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import handlers.chat as chat_mod
import main  # همان dispatcher واقعی (main.dp)


# ---- کلاینت OpenAI جعلی ------------------------------------------------
class FakeOpenAIClient:
    """به‌جای فراخوانی واقعی، پاسخی ثابت برمی‌گرداند و فراخوانی‌ها را ثبت می‌کند."""

    def __init__(self) -> None:
        self.calls: list = []

    @property
    def chat(self) -> "FakeChat":
        return FakeChat(self)

    def record(self, kwargs: dict) -> None:
        self.calls.append(kwargs)


class FakeChat:
    def __init__(self, root: FakeOpenAIClient) -> None:
        self._root = root
        self.completions = FakeCompletions(self._root)


class FakeCompletions:
    def __init__(self, root: FakeOpenAIClient) -> None:
        self._root = root

    async def create(self, **kwargs):
        self._root.record(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="این یک پاسخ تستی از مدل است. 🤖")
                )
            ]
        )


# ---- ابزار کمکی -------------------------------------------------------
def make_update(user_id: int, text: str, message_id: int) -> Update:
    return Update(
        update_id=message_id,
        message=Message(
            message_id=message_id,
            date=datetime.now(),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Tester"),
            text=text,
        ),
    )


@pytest.fixture
async def fake_client(tmp_path, monkeypatch):
    # دیتابیس موقت ایزوله: سهمیه AI و کاتالوگ از فاز ۵ در DB هستند و نباید به shop.db محیط وابسته باشند.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'step1.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    fc = FakeOpenAIClient()
    # جایگزینی کلاینت واقعی در ماژول handlers.chat
    monkeypatch.setattr(chat_mod, "client", fc)
    # مقدار جعلی برای رد شدن از چکِ «کلید تنظیم نشده»
    monkeypatch.setattr(chat_mod, "OPENAI_API_KEY", "test-key")
    chat_mod._history.clear()
    chat_mod._catalog_cache.update(at=0.0, text="")
    yield fc
    await engine.dispose()


@pytest.mark.asyncio
async def test_full_flow(fake_client):
    dp: Dispatcher = main.dp

    async with BotTestEnvironment(dispatcher=dp) as env:
        user_id = 777000
        # ثبت کاربر و چت خصوصی در محیط شبیه‌سازی‌شده
        env.add_user(id=user_id)
        env.add_private_chat(user_id)

        # ۱) /start → منوی خریدار؛ مدل صدا زده نمی‌شود
        await env.feed(make_update(user_id, "/start", 1001))
        out = await env.wait_for_message_in(user_id)
        text = list(out.values())[-1].text
        assert "خوش آمدید" in text, f"/start پیام اشتباه فرستاد: {text}"
        assert fake_client.calls == [], "دستور /start نباید به مدل فرستاده شود!"

        # ۲) /help → راهنما
        await env.feed(make_update(user_id, "/help", 2001))
        out = await env.wait_for_message_in(user_id)
        text = list(out.values())[-1].text
        assert "فروشگاه" in text, f"/help پیام اشتباه فرستاد: {text}"

        # ۳) متن آزاد بدون فعال‌سازی AI → مدل صدا زده نمی‌شود، راهنمایی به منو
        await env.feed(make_update(user_id, "سلام، حالت چطوره؟", 3001))
        out = await env.wait_for_message_in(user_id)
        text = list(out.values())[-1].text
        assert "هوش مصنوعی" in text, f"متن آزاد باید به منو هدایت کند: {text}"
        assert fake_client.calls == [], "بدون دکمه‌ی AI نباید هزینه‌ی مدل مصرف شود"

        # ۴) دکمه‌ی «💬 هوش مصنوعی» → حالت گفتگو
        await env.feed(make_update(user_id, "💬 هوش مصنوعی", 4001))
        await env.wait_for_message_in(user_id)

        # ۵) متن در حالت AI → مدل صدا زده می‌شود و تاریخچه ساخته می‌شود
        await env.feed(make_update(user_id, "سلام، حالت چطوره؟", 5001))
        out = await env.wait_for_message_in(user_id)
        text = list(out.values())[-1].text
        assert "پاسخ تستی" in text, f"پاسخ مدل اشتباه است: {text}"
        assert len(fake_client.calls) == 1, "باید دقیقاً یک بار مدل صدا زده می‌شد"
        assert len(chat_mod._history[user_id]) == 3  # system + user + assistant

        # ۶) /clear → تاریخچه خالی می‌شود
        await env.feed(make_update(user_id, "/clear", 6001))
        out = await env.wait_for_message_in(user_id)
        text = list(out.values())[-1].text
        assert "پاک شد" in text, f"/clear پیام اشتباه فرستاد: {text}"
        assert chat_mod._history.get(user_id) is None


# ---- تست‌های واحد منطق داخلی -----------------------------------------
def test_split_short():
    parts = chat_mod._split("سلام دنیا")
    assert parts == ["سلام دنیا"]


def test_split_long():
    long = "خط\n" * 2000  # بسیار طولانی‌تر از ۴۰۰۰ کاراکتر
    parts = chat_mod._split(long, limit=4000)
    assert all(len(p) <= 4000 for p in parts)
    assert len(parts) > 1


def test_get_history_initial():
    chat_mod._history.clear()
    h = chat_mod._get_history(999)
    assert h[0]["role"] == "system"
    # فراخوانی دوباره همان لیست را برمی‌گرداند
    assert chat_mod._get_history(999) is h
