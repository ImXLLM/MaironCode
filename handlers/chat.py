"""گفتگو با هوش مصنوعی (OpenAI-compatible) و پاسخ به متن‌های بی‌حالت.

هزینه‌ی مدل فقط وقتی مصرف می‌شود که کاربر دکمه‌ی «💬 هوش مصنوعی» را زده باشد.
تاریخچه‌ی هر کاربر به MAX_HISTORY پیام محدود است تا حافظه و هزینه کنترل شود.
"""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from openai import AsyncOpenAI

from config import OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL
from handlers.keyboards import AiChat, ai_keyboard, main_menu_keyboard

router = Router()

try:
    client = AsyncOpenAI(api_key=OPENAI_API_KEY or "missing-api-key", base_url=OPENAI_BASE_URL)
except Exception:  # noqa: BLE001 - بدون کلید یا تنظیم بد، بات بالا بماند و AI غیرفعال شود
    client = None

MAX_HISTORY = 20  # تعداد پیام‌های کاربر و دستیار که نگه داشته می‌شوند (به‌علاوه‌ی پرامپت سیستمی)

_history: dict[int, list[dict[str, str]]] = {}

SYSTEM_PROMPT = (
    "You are a helpful, friendly, and concise assistant for a digital goods shop. "
    "Always reply in the same language the user writes in."
)


def _get_history(user_id: int) -> list[dict[str, str]]:
    return _history.setdefault(user_id, [{"role": "system", "content": SYSTEM_PROMPT}])


def _trim(history: list[dict[str, str]]) -> None:
    """پرامپت سیستمی را نگه می‌دارد و فقط آخرین MAX_HISTORY پیام را."""
    if len(history) > MAX_HISTORY + 1:
        del history[1: len(history) - MAX_HISTORY]


@router.message(Command("clear"))
async def cmd_clear(message: Message) -> None:
    _history.pop(message.from_user.id, None)
    await message.answer("🧹 تاریخچه مکالمه پاک شد.")


@router.message(AiChat.active, F.text)
async def chat_handler(message: Message, state: FSMContext) -> None:
    if not OPENAI_API_KEY or client is None:
        await message.answer("⚠️ سرویس هوش مصنوعی فعال نیست.")
        return

    history = _get_history(message.from_user.id)
    history.append({"role": "user", "content": message.text})
    _trim(history)

    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        resp = await client.chat.completions.create(model=OPENAI_MODEL, messages=history, temperature=0.7)
        answer = resp.choices[0].message.content or ""
    except Exception:  # noqa: BLE001 - هر خطای مدل به کاربر گفته می‌شود و تاریخچه برمی‌گردد
        history.pop()
        await message.answer("⚠️ پاسخ از هوش مصنوعی گرفته نشد. دوباره تلاش کنید.")
        return

    history.append({"role": "assistant", "content": answer})
    _trim(history)
    for part in _split(answer):
        await message.answer(part, reply_markup=ai_keyboard())


@router.message(F.text)
async def fallback_text(message: Message, state: FSMContext) -> None:
    """متن بی‌حالت: به‌جای فراخوانی مدل، کاربر را به منو راهنمایی می‌کند."""
    await message.answer(
        "از دکمه‌های منو استفاده کنید. برای پرسش آزاد، «💬 هوش مصنوعی» را بزنید.",
        reply_markup=main_menu_keyboard(message.from_user.id),
    )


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
