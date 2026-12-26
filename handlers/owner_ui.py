"""متن مراحل، کیبوردها و خلاصه‌ی محصول برای فرم افزودن محصول (بدون وضعیت یا هندلر)."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

MAX_FILE_BYTES = 20 * 1024 * 1024  # سقف دانلود بات تلگرام
MAX_DESCRIPTION = 3500  # کارت محصول باید در یک پیام جا شود (تلگرام حداکثر ۴۰۹۶ کاراکتر)


LICENSES = {"personal": "استفاده شخصی", "commercial": "استفاده تجاری"}


TOTAL_STEPS = 7


STEP_PREFIX = re.compile(r"^\d/\d — ")


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


CANCEL = ("❌ لغو", "ap:cancel")


SKIP = ("⏭ رد کردن", "ap:skip")


def _parse_price(text: str) -> str | None:
    try:
        value = Decimal(text.strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return format(value.normalize(), "f")


def _step(n: int, text: str) -> str:
    return f"{n}/{TOTAL_STEPS} — {text}"


def _prompt_name():
    return _step(1, "نام محصول را بنویس:"), _kb([[CANCEL]])


def _prompt_price():
    return (
        _step(2, "قیمت به USDT؟ یکی از دکمه‌ها را بزن یا عدد بنویس (مثلاً 12.5)."),
        _kb([
            [("5", "ap:price:5"), ("10", "ap:price:10"), ("25", "ap:price:25")],
            [("50", "ap:price:50"), ("100", "ap:price:100")],
            [CANCEL],
        ]),
    )


def _prompt_version():
    return _step(3, "نسخه؟ بنویس یا یکی را انتخاب کن."), _kb([[("1.0.0", "ap:ver:1.0.0"), SKIP], [CANCEL]])


def _prompt_description():
    return _step(4, "توضیح کامل محصول را بنویس (چه چیزی داخل زیپ است و چه کاری انجام می‌دهد). این فیلد اجباری است."), _kb([[CANCEL]])


def _prompt_license():
    return (
        _step(5, "نوع لایسنس؟"),
        _kb([
            [("استفاده شخصی", "ap:lic:personal"), ("استفاده تجاری", "ap:lic:commercial")],
            [SKIP],
            [CANCEL],
        ]),
    )


def _prompt_image():
    return (
        _step(6, "عکس(ها) را بفرست. عکس اول کاور است و این فیلد اجباری است.\n"
                 "📐 اندازه‌ی پیشنهادی: ۱۲۸۰×۷۲۰ پیکسل (نسبت ۱۶:۹، افقی).\n"
                 "حداقل ضلع ۳۲۰ پیکسل و حداکثر ۱۰ مگابایت. بهتر است عکس را «فایل/Document» بفرستی تا تلگرام فشرده نکند.\n"
                 "وقتی تمام شد ✅ تمام را بزن."),
        _kb([[("✅ تمام", "ap:imgdone")], [CANCEL]]),
    )


def _prompt_tags():
    return (
        "🔖 برچسب‌ها را با کاما بنویس، مثلاً: پایتون, داشبورد, بات",
        _kb([[SKIP], [CANCEL]]),
    )


def _prompt_file():
    return _step(7, "فایل زیپ محصول را بفرست (حداکثر ۲۰ مگابایت)."), _kb([[CANCEL]])


def _summary_kb() -> InlineKeyboardMarkup:
    return _kb([
        [("✏️ نام", "ap:edit:name"), ("💰 قیمت", "ap:edit:price")],
        [("🏷 نسخه", "ap:edit:version"), ("📝 توضیح", "ap:edit:description")],
        [("📜 لایسنس", "ap:edit:license"), ("🖼 عکس", "ap:edit:image")],
        [("🗂 دسته", "ap:cat"), ("🔖 برچسب", "ap:edit:tags")],
        [("👁 پیش‌نمایش", "ap:preview")],
        [("✅ ثبت و منتشر", "ap:confirm:pub"), ("📝 ثبت پیش‌نویس", "ap:confirm:draft")],
        [CANCEL],
    ])


def _summary(data: dict) -> str:
    gallery = len(data.get("extra_file_ids") or [])
    images = "ندارد" if not data.get("image_file_id") else f"دارد ✅ (گالری: {gallery} عکس اضافه)"
    return (
        "📋 خلاصه‌ی محصول:\n\n"
        f"نام: {data['name']}\n"
        f"قیمت: {data['price']} USDT\n"
        f"نسخه: {data.get('version') or '—'}\n"
        f"لایسنس: {data.get('license') or '—'}\n"
        f"دسته: {data.get('category_name') or '—'}\n"
        f"برچسب: {data.get('tags') or '—'}\n"
        f"عکس: {images}\n"
        f"توضیح: {data.get('description') or '—'}\n"
        f"فایل: {data['file_name']} ({data['file_size'] // 1024} KB، {data.get('zip_entries', '?')} فایل داخل زیپ)\n\n"
        "هر فیلد را می‌خواهی عوض کنی، دکمه‌ی همان را بزن. وقتی آماده بود، ثبت کن."
    )
