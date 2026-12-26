"""گزارش فروش برای مالک.

قواعد گزارش (هر عدد یک تعریف مشخص دارد):
- «فروش موفق» و «درآمد»: فقط فاکتورهای PAID. درآمد جمع مبلغ دقیق دریافتی (expected_micro) است.
- «در انتظار»: فاکتورهای PENDING و DETECTED (پرداخت دیده شده ولی هنوز تأیید نهایی نشده).
- «منقضی»: فاکتورهایی که مهلت پرداختشان گذشته و پرداخت نشده است.
- «تحویل‌نشده»: PAID با delivered_at خالی. این‌ها باید بررسی شوند و در صورت نیاز با «خریدهای من» دوباره ارسال شوند.
- بازه‌ها بر اساس زمان پرداخت نیستند، بر اساس زمان ساخت فاکتور (created_at) هستند؛ همه به وقت UTC.
- محصول حذف‌شده با نام «حذف‌شده» نمایش داده می‌شود و در آمار محصول‌ها جداگانه شمرده می‌شود.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy import func, select

from database import Product, get_session
from handlers.keyboards import BTN_SALES
from handlers.owner import is_owner
from payments.models import Invoice
from payments.usdt import format_micro

router = Router()

DAY = 86_400
RECENT_LIMIT = 10
UNDELIVERED_SHOWN = 5
TOP_PRODUCTS = 5
TELEGRAM_LIMIT = 4000


def _fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M")


def _window_totals(paid_rows, since: int | None) -> tuple[int, int]:
    count = total = 0
    for inv in paid_rows:
        if since is None or inv.created_at >= since:
            count += 1
            total += inv.expected_micro
    return count, total


async def build_sales_report(now: int | None = None) -> str:
    now = int(time.time()) if now is None else now
    async with get_session() as s:
        paid_rows = (await s.execute(select(Invoice).where(Invoice.status == "PAID"))).scalars().all()
        pending = (await s.execute(select(func.count(Invoice.id))
                                   .where(Invoice.status.in_(["PENDING", "DETECTED"])))).scalar_one()
        expired = (await s.execute(select(func.count(Invoice.id))
                                   .where(Invoice.status == "EXPIRED"))).scalar_one()
        undelivered_ids = (await s.execute(
            select(Invoice.id).where(Invoice.status == "PAID", Invoice.delivered_at.is_(None))
            .order_by(Invoice.id)
        )).scalars().all()
        recent = (await s.execute(
            select(Invoice, Product).outerjoin(Product, Product.id == Invoice.product_id)
            .where(Invoice.status == "PAID").order_by(Invoice.id.desc()).limit(RECENT_LIMIT)
        )).all()

    all_count, all_total = _window_totals(paid_rows, None)
    day_count, day_total = _window_totals(paid_rows, now - DAY)
    week_count, week_total = _window_totals(paid_rows, now - 7 * DAY)

    by_product: dict[str, list[int]] = {}
    for inv in paid_rows:
        key = str(inv.product_id) if inv.product_id is not None else "deleted"
        bucket = by_product.setdefault(key, [0, 0])
        bucket[0] += 1
        bucket[1] += inv.expected_micro
    names = {}
    if by_product:
        async with get_session() as s:
            ids = [int(k) for k in by_product if k != "deleted"]
            if ids:
                for pid, name in (await s.execute(select(Product.id, Product.name).where(Product.id.in_(ids)))).all():
                    names[str(pid)] = name
    top = sorted(by_product.items(), key=lambda kv: (-kv[1][1], kv[0]))[:TOP_PRODUCTS]

    avg = all_total // all_count if all_count else 0
    lines = [
        "📊 گزارش فروش (وقت UTC)",
        "",
        f"همه‌ی زمان: {all_count} فروش، درآمد {format_micro(all_total)} USDT",
        f"۷ روز گذشته: {week_count} فروش، {format_micro(week_total)} USDT",
        f"۲۴ ساعت گذشته: {day_count} فروش، {format_micro(day_total)} USDT",
        f"میانگین هر فروش: {format_micro(avg)} USDT",
        "",
        f"در انتظار پرداخت: {pending}",
        f"منقضی‌شده (پرداخت نشده): {expired}",
        f"پرداخت‌شده ولی تحویل‌نشده: {len(undelivered_ids)}" + ("  ⚠️" if undelivered_ids else ""),
    ]
    if undelivered_ids:
        shown = ", ".join(f"#{i}" for i in undelivered_ids[:UNDELIVERED_SHOWN])
        more = f" و {len(undelivered_ids) - UNDELIVERED_SHOWN} مورد دیگر" if len(undelivered_ids) > UNDELIVERED_SHOWN else ""
        lines.append(f"  شماره فاکتور: {shown}{more}")

    if top:
        lines += ["", "پرفروش‌ترین محصول‌ها (بر اساس درآمد):"]
        for key, (count, total) in top:
            name = "حذف‌شده" if key == "deleted" else names.get(key, f"#{key}")
            lines.append(f"• {name}: {count} فروش، {format_micro(total)} USDT")

    lines += ["", "آخرین فروش‌ها:"]
    for inv, product in recent:
        name = product.name if product else "حذف‌شده"
        flag = "" if inv.delivered_at else " ⚠️ تحویل‌نشده"
        lines.append(f"• #{inv.id} {name} — {format_micro(inv.expected_micro)} USDT — {_fmt_time(inv.created_at)}{flag}")
    if not recent:
        lines.append("هنوز فروشی ثبت نشده است.")

    text = "\n".join(lines)
    if len(text) > TELEGRAM_LIMIT:
        text = text[: TELEGRAM_LIMIT - 20].rstrip() + "\n…(ادامه ندارد)"
    return text


@router.message(Command("sales"))
@router.message(F.text == BTN_SALES)
async def sales_report(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer("این بخش فقط برای مالک فروشگاه است.")
        return
    await message.answer(await build_sales_report())
