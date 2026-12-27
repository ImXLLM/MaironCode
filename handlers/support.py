"""پشتیبانی با تیکت.

هر گفتگوی خریدار یک تیکت است و همه‌ی پیام‌ها (خریدار و مالک) ذخیره می‌شوند.
وضعیت تیکت:
- OPEN: منتظر جواب مالک
- ANSWERED: مالک جواب داده، منتظر خریدار
- CLOSED: بسته شده؛ پیام بعدی خریدار تیکت تازه‌ای باز می‌کند

مالک از پیام فوروارد شده دکمه‌های «پاسخ»، «پاسخ آماده» و «بستن» را دارد.
خریدار زیر جواب مالک «مشکلم حل شد» را می‌بیند.
"""
from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select, update

from database import AnalyticsEvent, SupportMessage, SupportTicket, get_session
from handlers.keyboards import (
    BTN_BACK,
    BTN_SUPPORT,
    Support,
    main_menu_keyboard,
    owner_id,
)
from handlers.owner import is_owner
from timeutil import fmt_local, now_ts

router = Router()
log = logging.getLogger("support")

OPEN, ANSWERED, CLOSED = "OPEN", "ANSWERED", "CLOSED"
STATUS_FA = {OPEN: "منتظر پاسخ مالک", ANSWERED: "پاسخ داده شده", CLOSED: "بسته"}
MAX_TEXT = 3500
THREAD_LIMIT = 8
NO_TEXT = "[فایل یا عکس]"

CANNED_REPLIES = (
    "سلام، پیام شما دریافت شد. لطفاً شماره فاکتور یا نام محصول را بفرستید تا بررسی کنیم.",
    "مشکل شما در حال بررسی است. نتیجه را همین‌جا اطلاع می‌دهیم.",
    "فایل خریداری‌شده در بخش «📥 خریدهای من» در دسترس است. اگر دریافت نشد، همین‌جا بگویید.",
    "پرداخت شما با هش تراکنش بررسی می‌شود. لطفاً هش تراکنش را بفرستید.",
    "ممنون که خرید کردید. اگر سؤال دیگری دارید، بنویسید.",
)


class OwnerReply(StatesGroup):
    """مالک متن جواب را برای یک تیکت می‌نویسد."""
    waiting = State()


def _now() -> int:
    return now_ts()


def _fmt_time(ts: int) -> str:
    return fmt_local(ts)


def parse_ticket_id(data: str | None) -> int | None:
    """شناسه‌ی تیکت را از callback_data مثل «sr:12» می‌خواند؛ اگر معتبر نبود None."""
    if not data or ":" not in data:
        return None
    raw = data.split(":")[1].split(":")[0]
    return int(raw) if raw.isdigit() else None


# ----- دسترسی به دیتابیس -----

async def record_buyer_message(user_id: int, name: str, username: str | None, text: str) -> int:
    """پیام خریدار را ثبت می‌کند و شناسه‌ی تیکت باز (یا تازه‌ساخته) را برمی‌گرداند."""
    now = _now()
    async with get_session() as s:
        ticket = (await s.execute(
            select(SupportTicket).where(SupportTicket.user_id == user_id, SupportTicket.status != CLOSED)
            .order_by(SupportTicket.id.desc()).limit(1)
        )).scalars().first()
        if ticket is None:
            ticket = SupportTicket(user_id=user_id, user_name=(name or "-")[:200], username=username,
                                   status=OPEN, created_at=now, updated_at=now)
            s.add(ticket)
            await s.flush()
            s.add(AnalyticsEvent(user_id=user_id, event_name="ticket_created", detail="",
                                 created_at=now))
        else:
            ticket.status = OPEN
            ticket.updated_at = now
            ticket.user_name = (name or "-")[:200]
            ticket.username = username
        s.add(SupportMessage(ticket_id=ticket.id, sender="buyer", text=text[:MAX_TEXT], created_at=now))
        return ticket.id


async def ticket_user_id(ticket_id: int) -> int | None:
    async with get_session() as s:
        return (await s.execute(select(SupportTicket.user_id).where(SupportTicket.id == ticket_id))).scalar_one_or_none()


async def latest_open_ticket_id(user_id: int) -> int | None:
    async with get_session() as s:
        return (await s.execute(
            select(SupportTicket.id).where(SupportTicket.user_id == user_id, SupportTicket.status != CLOSED)
            .order_by(SupportTicket.id.desc()).limit(1)
        )).scalar_one_or_none()


async def record_owner_message(ticket_id: int, text: str) -> None:
    now = _now()
    async with get_session() as s:
        await s.execute(update(SupportTicket).where(SupportTicket.id == ticket_id)
                        .values(status=ANSWERED, updated_at=now))
        s.add(SupportMessage(ticket_id=ticket_id, sender="owner", text=text[:MAX_TEXT], created_at=now))


async def set_status(ticket_id: int, status: str, user_id: int | None = None) -> bool:
    """وضعیت تیکت را عوض می‌کند. اگر user_id داده شود، فقط صاحب تیکت می‌تواند تغییر دهد."""
    async with get_session() as s:
        ticket = await s.get(SupportTicket, ticket_id)
        if ticket is None or (user_id is not None and ticket.user_id != user_id):
            return False
        ticket.status = status
        ticket.updated_at = _now()
        return True


async def render_thread(ticket_id: int) -> str | None:
    async with get_session() as s:
        ticket = await s.get(SupportTicket, ticket_id)
        if ticket is None:
            return None
        msgs = (await s.execute(
            select(SupportMessage).where(SupportMessage.ticket_id == ticket_id)
            .order_by(SupportMessage.id.desc()).limit(THREAD_LIMIT)
        )).scalars().all()
    who = f"{ticket.user_name} ({'@' + ticket.username if ticket.username else 'بدون یوزرنیم'})"
    lines = [
        f"🎫 تیکت #{ticket.id} — {STATUS_FA.get(ticket.status, ticket.status)}",
        f"خریدار: {who}",
        f"آیدی: {ticket.user_id}",
        "",
    ]
    for m in reversed(msgs):
        label = "👤 خریدار" if m.sender == "buyer" else "🛠 مالک"
        lines.append(f"{label} ({_fmt_time(m.created_at)}):\n{m.text}")
        lines.append("")
    return "\n".join(lines).strip()


# ----- کیبوردهای inline -----

def owner_ticket_kb(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✉️ پاسخ", callback_data=f"sr:{ticket_id}", style="primary"),
         InlineKeyboardButton(text="📋 پاسخ آماده", callback_data=f"sc:{ticket_id}", style="primary")],
        [InlineKeyboardButton(text="✅ بستن تیکت", callback_data=f"sx:{ticket_id}", style="success")],
    ])


def buyer_close_kb(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ مشکلم حل شد", callback_data=f"bc:{ticket_id}", style="success"),
    ]])


async def deliver_to_ticket(bot: Bot, ticket_id: int, text: str) -> bool:
    """جواب مالک را برای خریدار می‌فرستد؛ فقط وقتی ارسال موفق بود، در تاریخچه ثبت می‌شود."""
    buyer = await ticket_user_id(ticket_id)
    if buyer is None:
        return False
    try:
        await bot.send_message(buyer, f"📞 پاسخ پشتیبانی:\n\n{text}", reply_markup=buyer_close_kb(ticket_id))
    except Exception:
        log.exception("deliver to ticket %s failed", ticket_id)
        return False
    await record_owner_message(ticket_id, text)
    return True


# ----- خریدار -----

@router.message(F.text == BTN_SUPPORT)
async def start_support(message: Message, state: FSMContext) -> None:
    if owner_id() is None:
        await message.answer("پشتیبانی در حال حاضر در دسترس نیست.")
        return
    await state.set_state(Support.waiting)
    await message.answer(
        "📞 پیام خود را بنویسید (متن، عکس یا فایل). مشکل را کامل شرح دهید تا سریع‌تر جواب بگیرید.\n"
        "هر پیام به همان گفتگوی قبلی اضافه می‌شود تا تاریخچه‌اش حفظ شود.\n"
        "برای انصراف «🔙 بازگشت به منو» را بزنید.",
    )


@router.message(Support.waiting, F.text == BTN_BACK)
async def cancel_support(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🏠 منو", reply_markup=main_menu_keyboard(message.from_user.id))


@router.message(Support.waiting)
async def forward_to_owner(message: Message, state: FSMContext) -> None:
    oid = owner_id()
    user = message.from_user
    await state.clear()
    if oid is None:
        await message.answer("پشتیبانی در حال حاضر در دسترس نیست.", reply_markup=main_menu_keyboard(user.id))
        return
    name = user.full_name or "-"
    username = f"@{user.username}" if user.username else "بدون یوزرنیم"
    text = message.text or message.caption or NO_TEXT
    try:
        ticket_id = await record_buyer_message(user.id, name, user.username, text)
        await message.bot.forward_message(chat_id=oid, from_chat_id=message.chat.id, message_id=message.message_id)
        await message.bot.send_message(
            oid,
            f"🎫 تیکت #{ticket_id}\nاز: {name} ({username})\nآیدی: {user.id}",
            reply_markup=owner_ticket_kb(ticket_id),
        )
    except Exception:
        log.exception("support forward failed")
        await message.answer("⚠️ ارسال پیام انجام نشد. دوباره تلاش کنید.", reply_markup=main_menu_keyboard(user.id))
        return
    await message.answer("✅ پیام شما برای پشتیبانی ارسال شد. به‌زودی جواب می‌گیرید.",
                         reply_markup=main_menu_keyboard(user.id))


@router.callback_query(F.data.startswith("bc:"))
async def buyer_close(cb: CallbackQuery) -> None:
    tid = parse_ticket_id(cb.data)
    ok = tid is not None and await set_status(tid, CLOSED, user_id=cb.from_user.id)
    if not ok:
        await cb.answer("این تیکت متعلق به شما نیست.", show_alert=True)
        return
    await cb.answer("ممنون! تیکت بسته شد.")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        log.debug("could not clear buttons on ticket message", exc_info=True)


# ----- مالک: پاسخ، پاسخ آماده، بستن -----

async def _owner_cb_guard(cb: CallbackQuery) -> bool:
    if is_owner(cb.from_user.id):
        return True
    await cb.answer("این بخش فقط برای مالک است.", show_alert=True)
    return False


@router.callback_query(F.data.startswith("sr:"))
async def ask_reply(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _owner_cb_guard(cb):
        return
    tid = parse_ticket_id(cb.data)
    if tid is None or await ticket_user_id(tid) is None:
        await cb.answer("تیکت پیدا نشد.", show_alert=True)
        return
    await state.set_state(OwnerReply.waiting)
    await state.update_data(ticket_id=tid)
    await cb.message.answer(f"✍️ جواب تیکت #{tid} را بنویسید. برای انصراف «🔙 بازگشت به منو» را بزنید.")
    await cb.answer()


@router.message(OwnerReply.waiting, F.text)
async def send_owner_reply(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    tid = (await state.get_data()).get("ticket_id")
    await state.clear()
    ok = tid is not None and await deliver_to_ticket(message.bot, tid, message.text)
    await message.answer(
        f"✅ جواب تیکت #{tid} ارسال شد." if ok else "⚠️ ارسال نشد. تیکت پیدا نشد یا خریدار بات را بسته است.",
        reply_markup=main_menu_keyboard(message.from_user.id),
    )


@router.callback_query(F.data.startswith("sc:"))
async def show_canned(cb: CallbackQuery) -> None:
    if not await _owner_cb_guard(cb):
        return
    tid = parse_ticket_id(cb.data)
    if tid is None:
        await cb.answer()
        return
    rows = [[InlineKeyboardButton(text=f"{i + 1}) {text[:40]}…", callback_data=f"sk:{tid}:{i}")]
            for i, text in enumerate(CANNED_REPLIES)]
    await cb.message.answer(f"📋 پاسخ آماده را برای تیکت #{tid} انتخاب کنید:",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@router.callback_query(F.data.startswith("sk:"))
async def send_canned(cb: CallbackQuery) -> None:
    if not await _owner_cb_guard(cb):
        return
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit() or int(parts[2]) >= len(CANNED_REPLIES):
        await cb.answer("پاسخ نامعتبر است.", show_alert=True)
        return
    ok = await deliver_to_ticket(cb.bot, int(parts[1]), CANNED_REPLIES[int(parts[2])])
    await cb.answer("✅ ارسال شد." if ok else "⚠️ ارسال نشد.", show_alert=not ok)


@router.callback_query(F.data.startswith("sx:"))
async def owner_close(cb: CallbackQuery) -> None:
    if not await _owner_cb_guard(cb):
        return
    tid = parse_ticket_id(cb.data)
    buyer = await ticket_user_id(tid) if tid is not None else None
    if buyer is None or not await set_status(tid, CLOSED):
        await cb.answer("تیکت پیدا نشد.", show_alert=True)
        return
    try:
        await cb.bot.send_message(buyer, f"✅ تیکت #{tid} بسته شد. اگر مشکل ادامه داشت، دوباره پیام بدهید.")
    except Exception:
        log.exception("close notice to buyer failed")
    await cb.answer("تیکت بسته شد.")


# ----- سازگاری: /reply <آیدی خریدار> <متن> -----

@router.message(Command("reply"))
async def cmd_reply(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_owner(message.from_user.id):
        return  # برای غیرمالک بی‌صدا رد می‌شود
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[0].isdigit():
        await message.answer("فرمت: /reply <آیدی خریدار> <متن جواب>")
        return
    buyer = int(parts[0])
    tid = await latest_open_ticket_id(buyer)
    try:
        if tid is not None:
            ok = await deliver_to_ticket(bot, tid, parts[1])
            if not ok:
                raise RuntimeError("ارسال به خریدار انجام نشد")
        else:
            await bot.send_message(buyer, f"📞 پاسخ پشتیبانی:\n\n{parts[1]}")
        await message.answer("✅ ارسال شد.")
    except Exception as exc:  # noqa: BLE001 - خطای ارسال به خریدار به مالک نشان داده می‌شود
        await message.answer(f"⚠️ ارسال نشد: {exc}")
