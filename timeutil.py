"""زمان و مکان یکپارچه‌ی فروشگاه.

همه‌ی زمان‌ها در دیتابیس به‌صورت یونیکس (ثانیه، UTC) ذخیره می‌شوند.
منطقه‌ی زمانی فروشگاه (SHOP_TIMEZONE) فقط برای نمایش به کاربر و
تعیین «امروز» در گزارش‌ها و پرامپت هوش مصنوعی استفاده می‌شود.
"""
from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Africa/Cairo"


def load_timezone(name: str | None) -> ZoneInfo:
    """نام منطقه‌ی زمانی را بررسی می‌کند. نام نامعتبر یعنی خطای تنظیمات، نه حدس زدن."""
    key = (name or "").strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"SHOP_TIMEZONE نامعتبر است: {key!r} (نمونه: Africa/Cairo، Europe/Amsterdam)") from exc


SHOP_TZ: tzinfo = load_timezone(os.getenv("SHOP_TIMEZONE"))

WEEKDAYS = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یک‌شنبه")


def now_ts() -> int:
    return int(time.time())


def to_local(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, tz=SHOP_TZ)


def fmt_local(ts: int | None, *, with_zone: bool = False) -> str:
    """زمان محلی فروشگاه، مثلاً «2026-12-26 14:05» (با with_zone، نام منطقه هم اضافه می‌شود)."""
    if ts is None:
        return "—"
    local = to_local(ts)
    text = local.strftime("%Y-%m-%d %H:%M")
    if with_zone:
        text += f" ({local.tzname() or SHOP_TZ.key})"
    return text


def fmt_clock(ts: int | None) -> str:
    """فقط ساعت محلی، مثلاً «14:05»."""
    return "—" if ts is None else to_local(ts).strftime("%H:%M")


def fmt_remaining(seconds: int) -> str:
    """مدت باقی‌مانده به شکل خوانا: «۲۵ دقیقه»، «۱ ساعت و ۵ دقیقه»، یا «منقضی شده»."""
    if seconds <= 0:
        return "منقضی شده"
    minutes = (seconds + 59) // 60
    hours, minutes = divmod(minutes, 60)
    if hours == 0:
        return f"{minutes} دقیقه"
    if minutes == 0:
        return f"{hours} ساعت"
    return f"{hours} ساعت و {minutes} دقیقه"


def local_midnight_ts(now: int) -> int:
    """ابتدای امروز (نیمه‌شب محلی فروشگاه) به‌صورت یونیکس."""
    local = to_local(now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


def describe_now(now: int | None = None) -> str:
    """یک خط زمان و مکان برای پرامپت هوش مصنوعی؛ هر بار از ساعت واقعی ساخته می‌شود."""
    ts = now_ts() if now is None else now
    local = to_local(ts)
    offset = local.utcoffset() or timedelta(0)
    total = int(offset.total_seconds()) // 60
    sign = "+" if total >= 0 else "-"
    hh, mm = divmod(abs(total), 60)
    weekday = WEEKDAYS[local.weekday()]
    return (
        f"تاریخ و ساعت فعلی: {local.strftime('%Y-%m-%d %H:%M')} ({weekday})، "
        f"منطقه‌ی زمانی فروشگاه {SHOP_TZ.key} (UTC{sign}{hh:02d}:{mm:02d}). "
        "وقتی کاربر از «امروز»، «الان» یا ساعت حرف می‌زند، از همین زمان استفاده کن."
    )


def utc_iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")
