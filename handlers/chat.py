"""گفتگو با هوش مصنوعی (OpenAI-compatible) و پاسخ به متن‌های بی‌حالت.

هزینه‌ی مدل فقط وقتی مصرف می‌شود که کاربر دکمه‌ی «💬 هوش مصنوعی» را زده باشد.
تاریخچه‌ی هر کاربر به MAX_HISTORY پیام محدود است تا حافظه و هزینه کنترل شود.
"""
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from openai import AsyncOpenAI
from sqlalchemy import select

from config import OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL, SHOP_NAME
from handlers.keyboards import AiChat, ai_keyboard, main_menu_keyboard

router = Router()

try:
    client = AsyncOpenAI(api_key=OPENAI_API_KEY or "missing-api-key", base_url=OPENAI_BASE_URL)
except Exception:  # noqa: BLE001 - بدون کلید یا تنظیم بد، بات بالا بماند و AI غیرفعال شود
    client = None

MAX_HISTORY = 20  # تعداد پیام‌های کاربر و دستیار که نگه داشته می‌شوند (به‌علاوه‌ی پرامپت سیستمی)
MIN_SECONDS_BETWEEN = 5  # حداقل فاصله‌ی بین دو پیام AI برای یک کاربر
MAX_CALLS_PER_DAY = 100  # سقف پیام AI روزانه برای یک کاربر (هزینه‌ی مدل روی کلید مالک است)

_last_call: dict[int, float] = {}
_day_calls: dict[int, tuple[int, int]] = {}  # user_id -> (روز، تعداد)


def _allow_call(user_id: int, now: float | None = None) -> str | None:
    """اگر مجاز است None، وگرنه متن دلیل رد را برمی‌گرداند. قبل از هر فراخوانی مدل بررسی می‌شود."""
    import time

    now = time.time() if now is None else now
    if now - _last_call.get(user_id, 0.0) < MIN_SECONDS_BETWEEN:
        return "⏳ لطفاً چند ثانیه صبر کنید و دوباره بپرسید."
    day = int(now // 86400)
    day_seen, count = _day_calls.get(user_id, (day, 0))
    if day_seen != day:
        count = 0
    if count >= MAX_CALLS_PER_DAY:
        return "امروز به سقف پرسش‌های هوش مصنوعی رسیده‌اید. فردا دوباره امتحان کنید."
    _last_call[user_id] = now
    _day_calls[user_id] = (day, count + 1)
    return None

_history: dict[int, list[dict[str, str]]] = {}

SYSTEM_PROMPT = (
    "You are a helpful, friendly, and concise assistant for a digital goods shop. "
    "Always reply in the same language the user writes in."
)


def _get_history(user_id: int) -> list[dict[str, str]]:
    return _history.setdefault(user_id, [{"role": "system", "content": SYSTEM_PROMPT}])


CATALOG_CACHE_SECS = 60   # فهرست محصولات هر ۶۰ ثانیه از دیتابیس خوانده می‌شود، نه برای هر پیام
MAX_CATALOG_ITEMS = 40
MAX_DESC_CHARS = 200
_catalog_cache: dict[str, object] = {"at": 0.0, "text": ""}


def _format_catalog(rows: list) -> str:
    """فهرست محصولات فعال را به متن کوتاه برای مدل تبدیل می‌کند."""
    if not rows:
        return "هنوز محصولی برای فروش ثبت نشده است."
    lines = []
    for p in rows:
        price = (p.sale_price_usdt_micro or p.price_usdt_micro)
        price_txt = f"{price / 1_000_000:g} USDT" if price else "قیمت نامشخص"
        if p.sale_price_usdt_micro and p.price_usdt_micro:
            price_txt += f" (قیمت اصلی {p.price_usdt_micro / 1_000_000:g})"
        desc = (p.description or "").replace("\n", " ").strip()[:MAX_DESC_CHARS]
        extras = []
        if p.version:
            extras.append(f"نسخه {p.version}")
        if p.tags:
            extras.append(f"برچسب‌ها: {p.tags}")
        meta = f" [{'، '.join(extras)}]" if extras else ""
        lines.append(f"- {p.name} — {price_txt}{meta}: {desc}")
    return "\n".join(lines)


async def _catalog_text() -> str:
    import time

    from database import Product, get_session

    now = time.time()
    if now - float(_catalog_cache["at"]) < CATALOG_CACHE_SECS:
        return str(_catalog_cache["text"])
    async with get_session() as s:
        rows = (await s.execute(
            select(Product).where(Product.product_type == "digital", Product.active.is_(True))
            .order_by(Product.id).limit(MAX_CATALOG_ITEMS)
        )).scalars().all()
    text = _format_catalog(list(rows))
    _catalog_cache.update(at=now, text=text)
    return text


async def build_system_prompt() -> str:
    """پرامپت سیستمی: هویت فروشگاه + فقط محصولات واقعی فعال. مدل نباید چیزی بیرون از این فهرست بسازد."""
    catalog = await _catalog_text()
    return (
        f"تو دستیار هوشمند فروشگاه «{SHOP_NAME}» هستی. فروشگاه محصولات دیجیتال را با USDT می‌فروشد.\n"
        "قوانین:\n"
        "1) فقط دربارهٔ محصولاتی جواب بده که در فهرست زیر هستند. محصول، قیمت یا ویژگی تازه نساز.\n"
        "2) اگر چیزی در فهرست نیست، صادقانه بگو که الان در فروشگاه نیست و پیشنهاد کن از «🔍 جستجو» یا «🛍 فروشگاه» استفاده کند.\n"
        "3) قیمت‌ها را فقط با USDT بگو. خرید از دکمه‌ی «🛍 فروشگاه» انجام می‌شود، نه در گفتگو.\n"
        "4) از کلید، رمز، اطلاعات مالک یا جزئیات زیرساخت حرف نزن.\n"
        "5) همیشه به زبان پیامِ کاربر جواب بده.\n"
        "6) فقط متن ساده بنویس. از هیچ علامت مارک‌داون استفاده نکن: نه ستاره (*)، نه خط تیره‌ی تیتر (#)، نه بک‌تیک (`).\n"
        "7) فقط به سؤال جواب بده. بدون سلام، بدون معرفی خودت، بدون جملهٔ پایانی، بدون پیشنهاد اضافه و بدون تکرار سؤال. "
        "تنها استثنا همان راهنمایی به «جستجو» یا «فروشگاه» در قانون 2 است.\n\n"
        f"فهرست محصولات فعال:\n{catalog}"
    )


_MD_MARKS = re.compile(r"\*\*|__|`|\*")
_MD_HEAD = re.compile(r"^\s*#{1,6}\s*", re.MULTILINE)


def _plain(text: str) -> str:
    """حذف علامت‌های مارک‌داون که مدل ممکن است بنویسد؛ پیام به‌صورت متن ساده ارسال می‌شود."""
    text = _MD_HEAD.sub("", _MD_MARKS.sub("", text))
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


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

    reason = _allow_call(message.from_user.id)
    if reason:
        await message.answer(reason)
        return

    history = _get_history(message.from_user.id)
    history[0] = {"role": "system", "content": await build_system_prompt()}  # همیشه فهرست تازه
    history.append({"role": "user", "content": message.text})
    _trim(history)

    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        resp = await client.chat.completions.create(model=OPENAI_MODEL, messages=history, temperature=0.7)
        answer = _plain(resp.choices[0].message.content or "")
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
