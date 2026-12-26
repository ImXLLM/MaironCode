"""کیبوردها و متن دکمه‌های منو. منوی مالک فقط برای OWNER_TELEGRAM_ID دیده می‌شود."""
from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

import os

from handlers.owner import is_owner


def owner_id() -> int | None:
    raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return int(raw) if raw.isdigit() else None

# دکمه‌های خریدار
BTN_SHOP = "🛍 فروشگاه"
BTN_SEARCH = "🔍 جستجو"
BTN_AI = "💬 هوش مصنوعی"
BTN_HELP = "❓ راهنما"
BTN_PURCHASES = "📥 خریدهای من"
BTN_SUPPORT = "📞 پشتیبانی"
BTN_BACK = "🔙 بازگشت به منو"

# دکمه‌های مالک (فقط برای مالک نمایش داده می‌شوند)
BTN_ADD = "➕ افزودن محصول"
BTN_PRODUCTS = "📦 مدیریت محصولات"
BTN_BACKUP = "💾 بک‌آپ الان"
BTN_SALES = "📊 گزارش فروش"

OWNER_BUTTONS = (BTN_ADD, BTN_PRODUCTS, BTN_SALES, BTN_BACKUP)


class AiChat(StatesGroup):
    """کاربر در حالت گفتگو با هوش مصنوعی است؛ فقط در این حالت متن‌ها به مدل می‌روند."""
    active = State()


class Support(StatesGroup):
    """کاربر در حال نوشتن پیام برای پشتیبانی است."""
    waiting = State()


def main_menu_keyboard(user_id: int | None) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_SHOP), KeyboardButton(text=BTN_SEARCH)],
        [KeyboardButton(text=BTN_PURCHASES), KeyboardButton(text=BTN_SUPPORT)],
        [KeyboardButton(text=BTN_AI), KeyboardButton(text=BTN_HELP)],
    ]
    if is_owner(user_id):
        rows.insert(0, [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_PRODUCTS)])
        rows.insert(1, [KeyboardButton(text=BTN_SALES), KeyboardButton(text=BTN_BACKUP)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def ai_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_BACK)]], resize_keyboard=True)


HELP_TEXT = (
    "🛍 از «فروشگاه» همه‌ی محصولات را ببینید.\n"
    "🔍 از «جستجو» با یک کلمه پیدا کنید.\n"
    "🛒 روی «🛒 خرید با USDT» زیر هر محصول بزنید؛ مبلغ دقیق و آدرس پرداخت را می‌گیرید.\n"
    "📤 بعد از پرداخت، هش تراکنش را بفرستید؛ فایل بعد از تأیید شبکه می‌رسد.\n"
    "📥 «خریدهای من» فایل‌های خریداری‌شده را دوباره می‌فرستد.\n"
    "📞 «پشتیبانی» پیام شما را مستقیم به مالک می‌رساند.\n"
    "💬 «هوش مصنوعی» برای پرسش آزاد است."
)
