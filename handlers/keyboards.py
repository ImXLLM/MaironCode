"""کیبوردها و متن دکمه‌های منو. منوی مالک فقط برای OWNER_TELEGRAM_ID دیده می‌شود."""
from __future__ import annotations

import os

from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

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
BTN_PANEL = "🛠 پنل مدیریت"
BTN_TICKETS = "🎫 تیکت‌های باز"
BTN_LOOKUP = "👤 جستجوی خریدار"
BTN_TREASURY = "🏦 موجودی خزانه"
BTN_HEALTH = "🩺 وضعیت ربات پرداخت"
BTN_DATABASE = "🗄 دیتابیس و فضا"
BTN_METRICS = "📈 گزارش قیف فروش"
BTN_CATEGORIES = "📁 مدیریت دسته‌ها"
BTN_COUPONS = "🏷 کدهای تخفیف"
BTN_BROADCAST = "📣 پیام همگانی"

# همه‌ی دکمه‌های مالک؛ خریدار هیچ‌کدام را نمی‌بیند
OWNER_BUTTONS = (BTN_PANEL, BTN_ADD, BTN_PRODUCTS, BTN_SALES, BTN_BACKUP, BTN_TICKETS, BTN_LOOKUP, BTN_TREASURY, BTN_HEALTH, BTN_DATABASE, BTN_METRICS, BTN_CATEGORIES, BTN_COUPONS, BTN_BROADCAST)


class AiChat(StatesGroup):
    """کاربر در حالت گفتگو با هوش مصنوعی است؛ فقط در این حالت متن‌ها به مدل می‌روند."""
    active = State()


class Lookup(StatesGroup):
    """مالک آیدی خریدار را می‌فرستد تا وضعیتش را ببیند."""
    waiting = State()


class Support(StatesGroup):
    """کاربر در حال نوشتن پیام برای پشتیبانی است."""
    waiting = State()


class DbRestore(StatesGroup):
    """بازیابی دیتابیس از فایل ارسالی مالک (فقط روی دیتابیس خالی، با تأیید)."""
    confirming = State()
    waiting_file = State()


class CatAdmin(StatesGroup):
    """مالک در حال ویرایش دسته‌هاست (نام/آیکن/ساخت دسته تازه)."""
    waiting_text = State()


class BcastAdmin(StatesGroup):
    """مالک در حال ساخت پیام همگانی است (متن ← مخاطب ← تأیید نهایی)."""
    waiting_text = State()
    waiting_confirm = State()


class CpnAdmin(StatesGroup):
    """مالک در حال ساخت کد تخفیف تازه است (مراحل پشت سر هم در پنل)."""
    waiting_code = State()
    waiting_type = State()
    waiting_value = State()
    waiting_max_uses = State()
    waiting_expiry_days = State()


# رنگ دکمه‌ها (سبک تلگرام): آبی = مرور، سبز = کمک و هوش مصنوعی، قرمز = پشتیبانی.
# کلاینت‌های قدیمی رنگ را نادیده می‌گیرند و دکمه‌ها همچنان کار می‌کنند.
STYLE_BROWSE = "primary"
STYLE_HELP = "success"
STYLE_SUPPORT = "danger"


def _btn(text: str, style: str | None = None) -> KeyboardButton:
    return KeyboardButton(text=text, style=style)


def main_menu_keyboard(user_id: int | None) -> ReplyKeyboardMarkup:
    rows = [
        [_btn(BTN_SHOP, STYLE_BROWSE), _btn(BTN_SEARCH, STYLE_BROWSE)],
        [_btn(BTN_PURCHASES, STYLE_BROWSE), _btn(BTN_SUPPORT, STYLE_SUPPORT)],
        [_btn(BTN_AI, STYLE_HELP), _btn(BTN_HELP, STYLE_HELP)],
    ]
    if is_owner(user_id):
        rows.insert(0, [_btn(BTN_PANEL, STYLE_BROWSE)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def panel_keyboard() -> ReplyKeyboardMarkup:
    """پنل مدیریت مالک: همه‌ی کارهای مدیریتی اینجا هستند."""
    rows = [
        [_btn(BTN_ADD, STYLE_HELP), _btn(BTN_PRODUCTS, STYLE_BROWSE)],
        [_btn(BTN_TICKETS, STYLE_SUPPORT), _btn(BTN_LOOKUP, STYLE_BROWSE)],
        [_btn(BTN_SALES, STYLE_BROWSE), _btn(BTN_BACKUP)],
        [_btn(BTN_TREASURY, STYLE_BROWSE), _btn(BTN_HEALTH, STYLE_BROWSE)],
        [_btn(BTN_DATABASE, STYLE_BROWSE), _btn(BTN_METRICS, STYLE_BROWSE)],
        [_btn(BTN_CATEGORIES, STYLE_BROWSE), _btn(BTN_COUPONS, STYLE_BROWSE)],
        [_btn(BTN_BROADCAST, STYLE_BROWSE), _btn(BTN_BACK, STYLE_SUPPORT)],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def ai_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[_btn(BTN_BACK, STYLE_SUPPORT)]], resize_keyboard=True)


HELP_TEXT = (
    "🛍 از «فروشگاه» همه‌ی محصولات را ببینید.\n"
    "🔍 از «جستجو» با یک کلمه پیدا کنید.\n"
    "🛒 روی «🛒 خرید با USDT» زیر هر محصول بزنید؛ مبلغ دقیق و آدرس پرداخت را می‌گیرید.\n"
    "📤 بعد از پرداخت، هش تراکنش را بفرستید؛ فایل بعد از تأیید شبکه می‌رسد.\n"
    "📥 «خریدهای من» فایل‌های خریداری‌شده را دوباره می‌فرستد.\n"
    "📞 «پشتیبانی» پیام شما را مستقیم به مالک می‌رساند.\n"
    "💬 «هوش مصنوعی» برای پرسش آزاد است."
)
