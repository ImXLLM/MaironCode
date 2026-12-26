"""هندلر چت با هوش مصنوعی (OpenAI-compatible).

تاریخچه مکالمه به ازای هر کاربر در حافظه نگه داشته می‌شود.
برای نگهداری دائمی/مقیاس‌پذیر، این دیکشنری را با دیتابیس جایگزین کن.
"""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message
from openai import AsyncOpenAI

from config import OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL

router = Router()

# کلاینت غیرهمزمان OpenAI (با هر سرویس سازگار کار می‌کند).
# اگر کلید تنظیم نشده باشد، با مقدار جایگزین ساخته می‌شود تا import با خطا مواجه
# نشود؛ هندلر در زمان اجرا وجودِ کلید را بررسی می‌کند و پیام مناسب می‌دهد.
try:
    client = AsyncOpenAI(
        api_key=OPENAI_API_KEY or "missing-api-key",
        base_url=OPENAI_BASE_URL,
    )
except Exception:
    client = None

# تاریخچه مکالمه در حافظه: user_id -> لیست پیام‌ها
_history: dict[int, list[dict[str, str]]] = {}

SYSTEM_PROMPT = (
    "You are a helpful, friendly, and concise assistant. "
    "Always reply in the same language the user writes in."
)


def _get_history(user_id: int) -> list[dict[str, str]]:
    """تاریخچه کاربر را برمی‌گرداند (با پرامپت سیستمی در ابتدا)."""
    return _history.setdefault(
        user_id, [{"role": "system", "content": SYSTEM_PROMPT}]
    )


@router.message(Command("clear"))
async def cmd_clear(message: Message) -> None:
    _history.pop(message.from_user.id, None)
    await message.answer("🧹 تاریخچه مکالمه پاک شد.")


# پیام‌هایی که با «/» شروع می‌شوند (دستورات) اینجا پردازش نمی‌شوند
@router.message(F.text, ~F.text.startswith("/"))
async def chat_handler(message: Message) -> None:
    if not OPENAI_API_KEY:
        await message.answer("⚠️ کلید API تنظیم نشده. فایل .env را ببین.")
        return

    user_id = message.from_user.id
    history = _get_history(user_id)
    history.append({"role": "user", "content": message.text})

    # نشانگر «در حال نوشتن...» برای تجربه بهتر
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")

    try:
        resp = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=history,
            temperature=0.7,
        )
        answer = resp.choices[0].message.content
    except Exception as exc:  # در صورت خطا، پیام کاربر را حذف می‌کنیم
        history.pop()
        await message.answer(f"⚠️ خطا در ارتباط با مدل:\n{exc}")
        return

    history.append({"role": "assistant", "content": answer})

    # تقسیم پیام‌های طولانی (محدودیت ۴۰۹۶ کاراکتر تلگرام)
    for part in _split(answer):
        await message.answer(part)


def _split(text: str, limit: int = 4000) -> list[str]:
    """متن را به بخش‌های کوچک‌تر از محدودیت تلگرام می‌شکند."""
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts
