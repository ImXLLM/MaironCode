"""تایم‌لاین صورتحساب: ثبت رویدادها و نمایش آن‌ها به زمان محلی فروشگاه.

ثبت رویداد همیشه داخل همان تراکنش دیتابیس تغییر وضعیت انجام می‌شود،
پس تایم‌لاین هرگز با وضعیت واقعی فاکتور ناهماهنگ نمی‌شود.
"""
from __future__ import annotations

from sqlalchemy import select

from payments.models import InvoiceEvent
from timeutil import fmt_clock, now_ts

LABELS = {
    "CREATED": "صورتحساب ساخته شد",
    "DETECTED": "هش تراکنش ثبت شد",
    "PAID": "تراکنش تأیید شد",
    "REVERTED": "تراکنش از زنجیره رفت؛ دوباره در انتظار پرداخت",
    "EXPIRED": "مهلت پرداخت تمام شد",
    "DELIVERED": "فایل برای خریدار ارسال شد",
    "DELIVERY_FAILED": "ارسال فایل ناموفق بود (دوباره تلاش می‌شود)",
    "DELIVERY_STUCK": "ارسال نامشخص ماند؛ بررسی دستی لازم است",
    "ISSUE_REPORTED": "گزارش مشکل ثبت شد",
    "UNDERPAID": "پرداخت ناقص ثبت شد؛ در انتظار بررسی مالک",
    "UNDERPAID_APPROVED": "مالک پرداخت ناقص را تأیید کرد",
    "UNDERPAID_REJECTED": "مالک پرداخت ناقص را رد کرد",
}
MAX_DETAIL = 200


def record_event(s, invoice_id: int, kind: str, detail: str = "", now: int | None = None) -> None:
    """یک رویداد را به نشست فعلی اضافه می‌کند؛ commit با فراخواننده است."""
    if kind not in LABELS:
        raise ValueError(f"نوع رویداد ناشناخته: {kind}")
    s.add(InvoiceEvent(
        invoice_id=invoice_id,
        at=now_ts() if now is None else now,
        kind=kind,
        detail=(detail or "")[:MAX_DETAIL],
    ))


async def timeline_for(s, invoice_id: int) -> list[InvoiceEvent]:
    return list((await s.execute(
        select(InvoiceEvent).where(InvoiceEvent.invoice_id == invoice_id)
        .order_by(InvoiceEvent.at, InvoiceEvent.id)
    )).scalars().all())


def render_timeline(events: list[InvoiceEvent]) -> str:
    """خطوط تایم‌لاین با ساعت محلی؛ مثل «14:05  صورتحساب ساخته شد»."""
    if not events:
        return "هنوز رویدادی ثبت نشده است."
    lines = []
    for ev in events:
        label = LABELS.get(ev.kind, ev.kind)
        detail = " ".join((ev.detail or "").split())  # جزئیات یک خط است، حتی اگر متن خطا خط جدید داشته باشد
        lines.append(f"{fmt_clock(ev.at)}  {label}" + (f" ({detail})" if detail else ""))
    return "\n".join(lines)


STATUS_TEXT = {
    "PENDING": "در انتظار پرداخت",
    "DETECTED": "در انتظار تأیید شبکه",
    "PAID": "پرداخت شده",
    "EXPIRED": "منقضی شده",
    "UNDERPAID": "پرداخت ناقص — در انتظار بررسی مالک",
}
