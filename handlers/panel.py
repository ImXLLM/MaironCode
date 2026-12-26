"""پنل مدیریت مالک: همه‌ی دکمه‌های مدیریتی زیر یک دکمه‌ی «🛠 پنل مدیریت».

کارهای محصول، فروش، بک‌آپ در همان هندلرهای قبلی می‌مانند؛ این فایل ورودی پنل،
تیکت‌های باز و جستجوی خریدار را اضافه می‌کند. همه‌ی بخش‌ها فقط برای مالک هستند.
"""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import func, select

from database import SupportTicket, get_session
from handlers import support
from handlers.keyboards import (
    BTN_HEALTH,
    BTN_LOOKUP,
    BTN_PANEL,
    BTN_TICKETS,
    BTN_TREASURY,
    Lookup,
    main_menu_keyboard,
    panel_keyboard,
)
from backup import DB_HEARTBEAT, FULL_HEARTBEAT
from handlers.owner import is_owner
from monitoring import fmt_age
from payments.health import read_status
from payments.models import Invoice
from payments.networks import load_networks
from payments.rpc import METRICS
from payments.treasury import read_balances
from payments.usdt import format_micro
from payments.worker import MAX_DELIVERY_ATTEMPTS
from timeutil import fmt_local, now_ts

router = Router()
TICKET_LIST_LIMIT = 10
LOOKUP_RECENT = 5
DENIED = "این بخش فقط برای مالک فروشگاه است."


@router.message(Command("panel"))
@router.message(F.text == BTN_PANEL)
async def open_panel(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    await message.answer("🛠 پنل مدیریت", reply_markup=panel_keyboard())


@router.message(F.text == BTN_TICKETS)
async def list_open_tickets(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    async with get_session() as s:
        rows = (await s.execute(
            select(SupportTicket).where(SupportTicket.status == support.OPEN)
            .order_by(SupportTicket.updated_at.desc()).limit(TICKET_LIST_LIMIT)
        )).scalars().all()
        total_open = (await s.execute(
            select(func.count(SupportTicket.id)).where(SupportTicket.status == support.OPEN)
        )).scalar_one()
    if not rows:
        await message.answer("🎫 تیکت منتظر پاسخی نداریم.", reply_markup=panel_keyboard())
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"#{t.id} {t.user_name[:24]}", callback_data=f"tv:{t.id}", style="primary")]
        for t in rows
    ])
    more = f"\n(و {total_open - len(rows)} تیکت دیگر)" if total_open > len(rows) else ""
    await message.answer(f"🎫 تیکت‌های منتظر پاسخ: {total_open}{more}", reply_markup=kb)


@router.callback_query(F.data.startswith("tv:"))
async def view_ticket(cb: CallbackQuery) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer("این بخش فقط برای مالک است.", show_alert=True)
        return
    tid = support.parse_ticket_id(cb.data)
    text = await support.render_thread(tid) if tid is not None else None
    if text is None:
        await cb.answer("تیکت پیدا نشد.", show_alert=True)
        return
    await cb.message.answer(text, reply_markup=support.owner_ticket_kb(tid))
    await cb.answer()


@router.message(F.text == BTN_LOOKUP)
async def ask_lookup(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    await state.set_state(Lookup.waiting)
    await message.answer("👤 آیدی عددی تلگرام خریدار را بفرستید. برای انصراف «🔙 بازگشت به منو» را بزنید.")


@router.message(Lookup.waiting, F.text)
async def run_lookup(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("آیدی باید فقط عدد باشد.", reply_markup=panel_keyboard())
        return
    uid = int(raw)
    async with get_session() as s:
        tickets = (await s.execute(
            select(SupportTicket.id, SupportTicket.status, SupportTicket.user_name)
            .where(SupportTicket.user_id == uid).order_by(SupportTicket.id.desc())
        )).all()
        paid = (await s.execute(
            select(func.count(Invoice.id), func.coalesce(func.sum(Invoice.expected_micro), 0))
            .where(Invoice.user_id == uid, Invoice.status == "PAID")
        )).one()
        recent = (await s.execute(
            select(Invoice.id, Invoice.expected_micro).where(Invoice.user_id == uid, Invoice.status == "PAID")
            .order_by(Invoice.id.desc()).limit(LOOKUP_RECENT)
        )).all()
    if not tickets and paid[0] == 0:
        await message.answer(f"کاربری با آیدی {uid} در فروشگاه سابقه‌ای ندارد.", reply_markup=panel_keyboard())
        return
    name = tickets[0].user_name if tickets else "-"
    open_count = sum(1 for t in tickets if t.status != support.CLOSED)
    lines = [
        f"👤 خریدار {name} (آیدی {uid})",
        f"خرید موفق: {paid[0]} سفارش، جمع {format_micro(int(paid[1]))} USDT",
        f"تیکت: {len(tickets)} کل، {open_count} باز",
    ]
    for t in tickets[:LOOKUP_RECENT]:
        lines.append(f"• تیکت #{t.id}: {support.STATUS_FA.get(t.status, t.status)}")
    for inv_id, amount in recent:
        lines.append(f"• سفارش #{inv_id}: {format_micro(amount)} USDT")
    await message.answer("\n".join(lines), reply_markup=panel_keyboard())


@router.message(F.text == BTN_TREASURY)
async def show_treasury(message: Message, state: FSMContext) -> None:
    """موجودی خزانه: فقط خواندن. هیچ دکمه‌ی انتقال یا برداشتی وجود ندارد."""
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    nets = load_networks()
    if not nets:
        await message.answer("هیچ شبکه‌ی پرداختی تنظیم نشده است.", reply_markup=panel_keyboard())
        return
    balances = await read_balances(nets)
    lines = ["🏦 موجودی خزانه (فقط خواندنی)"]
    for b in balances:
        if b.micro is None:
            lines.append(f"• {b.network} {b.token}: ⚠️ {b.error}")
        else:
            lines.append(f"• {b.network} {b.token}: {format_micro(b.micro)} USDT")
    lines.append("")
    lines.append("این مقدار کل موجودی آدرس دریافت است و شامل مبلغ‌های تأیید‌نشده هم می‌شود.")
    await message.answer("\n".join(lines), reply_markup=panel_keyboard())


HEALTH_ICON = {"OK": "✅", "STALE": "⚠️", "NEVER": "❔"}


@router.message(F.text == BTN_HEALTH)
async def show_health(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    st = await read_status(now_ts())
    lines = [
        f"🩺 ربات پرداخت: {HEALTH_ICON[st.state]} {st.state}",
        f"آخرین ضربان: {fmt_local(st.last_beat, with_zone=True)}",
        f"آخرین اجرای بدون خطا: {fmt_local(st.last_ok, with_zone=True)}",
    ]
    if st.last_error:
        lines.append(f"آخرین خطا: {st.last_error}")
    if st.state == "STALE":
        lines.append("ربات پرداخت احتمالاً خاموش یا گیر کرده است. Railway را بررسی کنید.")
    await message.answer("\n".join(lines), reply_markup=panel_keyboard())


@router.message(Command("status"))
async def cmd_status(message: Message, state: FSMContext) -> None:
    """وضعیت یک‌نگاهه برای مالک: worker پرداخت، بک‌آپ‌ها، فاکتورهای گیرکرده، خزانه، RPC امروز."""
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    now = now_ts()
    lines = ["📊 وضعیت فروشگاه"]

    pay = await read_status(now)
    if pay.last_beat:
        beat_txt = f"{fmt_local(pay.last_beat, with_zone=True)} ({fmt_age(now - pay.last_beat)} پیش)"
    else:
        beat_txt = "هنوز ثبت نشده"
    lines.append(f"💳 پرداخت: {HEALTH_ICON[pay.state]} {pay.state} — آخرین ضربان: {beat_txt}")
    if pay.last_error:
        lines.append(f"   آخرین خطای پرداخت: {pay.last_error}")

    for label, beat_name in (("بک‌آپ دیتابیس", DB_HEARTBEAT), ("بک‌آپ کامل", FULL_HEARTBEAT)):
        bst = await read_status(now, name=beat_name)
        if bst.last_ok:
            lines.append(f"💾 {label}: آخرین موفق {fmt_local(bst.last_ok, with_zone=True)} "
                         f"({fmt_age(now - bst.last_ok)} پیش)")
        else:
            lines.append(f"💾 {label}: هنوز بک‌آپ موفق ثبت نشده")
        if bst.last_error:
            lines.append(f"   آخرین خطا: {bst.last_error}")

    async with get_session() as s:
        stuck = (await s.execute(
            select(func.count(Invoice.id)).where(
                Invoice.status == "PAID",
                Invoice.delivered_at.is_(None),
                Invoice.delivery_attempts >= MAX_DELIVERY_ATTEMPTS))).scalar_one()
    lines.append(f"📦 فاکتور پرداخت‌شده‌ی تحویل‌نشده‌ی گیرکرده: {stuck}")

    nets = load_networks()
    if nets:
        lines.append("🏦 خزانه:")
        for b in await read_balances(nets):
            if b.micro is None:
                lines.append(f"• {b.network} {b.token}: ⚠️ {b.error}")
            else:
                lines.append(f"• {b.network} {b.token}: {format_micro(b.micro)} USDT")

    snap = METRICS.snapshot()
    if snap:
        lines.append("📡 RPC امروز (موفق/ناموفق/محدودیت‌نرخ):")
        for url in sorted(snap):
            c = snap[url]
            lines.append(f"• {url}: {c['ok']}/{c['fail']}/{c['rl']}")

    await message.answer("\n".join(lines), reply_markup=panel_keyboard())
