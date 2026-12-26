"""گزارش مشکل پرداخت با کد پیگیری.

خریدار از زیر صورتحساب «🆘 پرداختم ولی مشکل دارم» را می‌زند، هش تراکنش را می‌فرستد،
و یک دلیل مشخص و کد پیگیری می‌گیرد. مالک خبر داده می‌شود و با /resolve می‌بندد.
/track کد  وضعیت را نشان می‌دهد.
"""
import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from database import get_session
from handlers.keyboards import main_menu_keyboard, owner_id
from handlers.owner import is_owner
from payments.diagnose import REASON_TEXT, diagnose
from payments.models import Invoice, PaymentIssue
from payments.networks import load_networks
from payments.rpc import RpcClient, RpcUnavailable
from payments.service import TX_HASH_RE, new_tracking_code
from payments.timeline import STATUS_TEXT, record_event, render_timeline, timeline_for
from timeutil import fmt_local, fmt_remaining, now_ts

router = Router()
log = logging.getLogger("issues")


class IssueReport(StatesGroup):
    waiting_hash = State()


def _owner_text(code: str, buyer: int, invoice_id: int | None, reason: str, detail: str, tx: str) -> str:
    return (
        f"🆘 گزارش مشکل پرداخت\n"
        f"کد پیگیری: {code}\n"
        f"خریدار: {buyer}\n"
        f"صورتحساب: #{invoice_id}\n"
        f"هش: {tx}\n"
        f"دلیل: {reason}\n"
        f"{detail}\n\n"
        f"بعد از رسیدگی: /resolve {code}"
    )


@router.callback_query(F.data.startswith("iss:"))
async def start_issue(cb: CallbackQuery, state: FSMContext) -> None:
    try:
        invoice_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    async with get_session() as s:
        inv = await s.get(Invoice, invoice_id)
    if inv is None or inv.user_id != cb.from_user.id:
        await cb.answer("این صورتحساب مال شما نیست.", show_alert=True)
        return
    await cb.answer()
    await state.set_state(IssueReport.waiting_hash)
    await state.update_data(invoice_id=invoice_id)
    await cb.message.answer(
        f"🔖 کد پیگیری این صورتحساب: {inv.tracking_code or '—'}\n"
        "هش تراکنشی را بفرستید که مشکل دارد (۶۶ کاراکتر با 0x).\n"
        "برای لغو: /cancel"
    )


@router.message(IssueReport.waiting_hash, F.text)
async def receive_issue_hash(message: Message, state: FSMContext) -> None:
    tx = (message.text or "").strip().lower()
    if not TX_HASH_RE.fullmatch(tx):
        await message.answer("هش نامعتبر است. هش باید ۶۶ کاراکتر و با 0x شروع شود. دوباره بفرستید یا /cancel.")
        return
    data = await state.get_data()
    invoice_id = data.get("invoice_id")
    user_id = message.from_user.id

    async with get_session() as s:
        inv = await s.get(Invoice, invoice_id) if invoice_id else None
    if inv is None or inv.user_id != user_id:
        await state.clear()
        await message.answer("این صورتحساب پیدا نشد.", reply_markup=main_menu_keyboard(user_id))
        return
    net = load_networks().get(inv.network)
    if net is None:
        await message.answer("شبکه‌ی این صورتحساب فعال نیست. به مالک خبر دهید.")
        return

    try:
        diag = await diagnose(RpcClient(net.rpc_urls), net, tx, inv)
    except RpcUnavailable:
        await message.answer("شبکه‌ی پرداخت موقتاً در دسترس نیست. چند دقیقه بعد دوباره بفرستید.")
        return
    except Exception:
        log.exception("diagnose failed for invoice %s", invoice_id)
        await message.answer("بررسی تراکنش انجام نشد. دوباره تلاش کنید یا به پشتیبانی خبر دهید.")
        return

    now = now_ts()
    async with get_session() as s:
        code = await new_tracking_code(s)
        s.add(PaymentIssue(tracking_code=code, user_id=user_id, invoice_id=inv.id, tx_hash=tx,
                           reason=diag.reason, detail=diag.detail, status="OPEN", created_at=now))
        record_event(s, inv.id, "ISSUE_REPORTED", code, now)
    await state.clear()
    await message.answer(
        f"🔖 کد پیگیری شما: {code}\n\n"
        f"نتیجه بررسی: {diag.detail}\n\n"
        f"این کد را نگه دارید. وضعیت با «/track {code}» دیده می‌شود.",
        reply_markup=main_menu_keyboard(user_id),
    )
    oid = owner_id()
    if oid is not None:
        try:
            await message.bot.send_message(oid, _owner_text(code, user_id, inv.id, diag.reason, diag.detail, tx))
        except Exception:
            log.exception("could not alert owner about issue %s", code)


@router.message(Command("track"))
async def cmd_track(message: Message, command: CommandObject) -> None:
    code = (command.args or "").strip().upper()
    if not code:
        await message.answer("فرمت: /track کد_پیگیری  (مثلاً /track PG3FA91C02)")
        return
    owner = is_owner(message.from_user.id)
    async with get_session() as s:
        issue = (await s.execute(select(PaymentIssue).where(PaymentIssue.tracking_code == code))).scalar_one_or_none()
        if issue is None:
            inv = (await s.execute(select(Invoice).where(Invoice.tracking_code == code))).scalar_one_or_none()
            if inv is None or (not owner and inv.user_id != message.from_user.id):
                await message.answer("کدی با این مشخصات پیدا نشد.")
                return
            events = await timeline_for(s, inv.id)
            await message.answer(_invoice_status_text(inv, events, now_ts()))
            return
    if not owner and issue.user_id != message.from_user.id:
        await message.answer("کدی با این مشخصات پیدا نشد.")
        return
    status = "حل شد ✅" if issue.status == "RESOLVED" else "در حال بررسی"
    await message.answer(
        f"🔖 کد پیگیری: {issue.tracking_code}\n"
        f"ثبت شده: {fmt_local(issue.created_at)}\n"
        f"وضعیت: {status}\n"
        f"دلیل: {REASON_TEXT.get(issue.reason, issue.reason)}\n"
        f"جزئیات: {issue.detail}"
    )


def _invoice_status_text(inv: Invoice, events: list, now: int) -> str:
    """وضعیت فعلی صورتحساب به‌همراه تایم‌لاین کامل آن، با زمان محلی فروشگاه."""
    lines = [
        f"🔖 کد پیگیری صورتحساب: {inv.tracking_code}",
        f"وضعیت فعلی: {STATUS_TEXT.get(inv.status, inv.status)}",
    ]
    if inv.status == "PENDING":
        lines.append(f"مهلت پرداخت تا {fmt_local(inv.expires_at, with_zone=True)} ({fmt_remaining(inv.expires_at - now)} مانده)")
    lines += ["", "تایم‌لاین:", render_timeline(events)]
    return "\n".join(lines)


@router.message(Command("resolve"))
async def cmd_resolve(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_owner(message.from_user.id):
        return  # بی‌صدا رد می‌شود
    code = (command.args or "").strip().upper()
    if not code:
        await message.answer("فرمت: /resolve کد_پیگیری")
        return
    async with get_session() as s:
        issue = (await s.execute(select(PaymentIssue).where(PaymentIssue.tracking_code == code))).scalar_one_or_none()
        if issue is None:
            await message.answer("کدی با این مشخصات پیدا نشد.")
            return
        issue.status = "RESOLVED"
        buyer = issue.user_id
    try:
        await bot.send_message(buyer, f"✅ گزارش شما با کد {code} بررسی و بسته شد.")
    except Exception:
        log.exception("could not notify buyer for %s", code)
    await message.answer(f"✅ {code} بسته شد.")
