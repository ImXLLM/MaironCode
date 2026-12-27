"""پنل مدیریت مالک: همه‌ی دکمه‌های مدیریتی زیر یک دکمه‌ی «🛠 پنل مدیریت».

کارهای محصول، فروش، بک‌آپ در همان هندلرهای قبلی می‌مانند؛ این فایل ورودی پنل،
تیکت‌های باز و جستجوی خریدار را اضافه می‌کند. همه‌ی بخش‌ها فقط برای مالک هستند.
"""
import asyncio
import logging
import shutil
import tempfile
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import delete, func, select, update

from broadcasting import audience_user_ids, create_campaign, opt_out_user
from database import (AiUsage, AnalyticsEvent, BroadcastCampaign, Category, Product,
                      ProductReview, SupportTicket, get_session)
from handlers import support
from handlers.keyboards import (
    BTN_CATEGORIES,
    BTN_BROADCAST,
    BTN_COUPONS,
    BTN_DATABASE,
    BTN_HEALTH,
    BTN_LOOKUP,
    BTN_METRICS,
    BTN_PANEL,
    BTN_TICKETS,
    BTN_TREASURY,
    BcastAdmin,
    CatAdmin,
    CpnAdmin,
    DbRestore,
    Lookup,
    main_menu_keyboard,
    owner_id,
    panel_keyboard,
)
from backup import (
    DB_HEARTBEAT,
    FULL_HEARTBEAT,
    backup_key,
    database_has_any_data,
    decrypt_file,
    missing_backup_files,
    restore_archive,
    run_backup_once,
)
from handlers.owner import is_owner
from monitoring import fmt_age
from retention import storage_report
from payments.health import read_status
from payments.models import ConsumedTransfer, Coupon, Invoice, PaymentIssue
from payments.service import redeem_coupon
from payments.timeline import record_event
from payments.networks import load_networks
from payments.rpc import METRICS
from payments.treasury import read_balances
from payments.usdt import format_micro, usdt_to_micro
from payments.worker import MAX_DELIVERY_ATTEMPTS
from timeutil import fmt_local, now_ts, to_local

log = logging.getLogger("panel")

router = Router()
TICKET_LIST_LIMIT = 10
LOOKUP_RECENT = 5
DENIED = "این بخش فقط برای مالک فروشگاه است."
# سقف دانلود فایل توسط بات تلگرام (همان سقف فرم مالک)؛ بازیابی بزرگ‌تر از این با دستور CLI است.
RESTORE_MAX_BYTES = 20 * 1024 * 1024

_RESTORE_BLOCKED = (
    "⛔ بازیابی متوقف شد: دیتابیس فعلی خالی نیست.\n\n"
    "برای اینکه حتی یک بایت از داده‌ها خراب نشود، بازیابی فقط روی دیتابیس کاملاً خالی انجام می‌شود "
    "(مثلاً اکانت جدید Railway بعد از مهاجرت).\n"
    "اگر می‌خواهی از همین دیتابیس نسخه امن داشته باشی، دکمه «دانلود بک‌آپ کامل» را بزن."
)

_RESTORE_HELP = (
    "📋 بازیابی فایل‌های بزرگ روی سرور (وقتی از سقف تلگرام بزرگ‌ترند):\n\n"
    "1) همه تکه‌ها را کنار هم بچسبان:\n"
    "cat shop-backup-*.part* > shop-backup.tar.gz.enc\n"
    "2) با همان کلید بک‌آپت رمزگشایی کن:\n"
    "python backup.py decrypt shop-backup.tar.gz.enc shop-backup.tar.gz\n"
    "3) روی دیتابیس خالی بازیابی کن:\n"
    "python backup.py restore shop-backup.tar.gz\n\n"
    "شرایط ایمنی: دیتابیس مقصد باید کاملاً خالی باشد؛ بازیابی روی دیتابیس پر خودش متوقف می‌شود. "
    "صحت فایل را با SHA-256 روی کپشن آخرین تکه چک کن."
)


def _fmt_bytes(n: int | None) -> str:
    if n is None:
        return "نامشخص"
    n = int(n)
    if n < 1024:
        return f"{n} B"
    if n < 1_000_000:
        return f"{n / 1024:.1f} KB"
    if n < 1_000_000_000:
        return f"{n / 1_000_000:.2f} MB"
    return f"{n / 1_000_000_000:.2f} GB"


def _pct(used: int, quota: int) -> int:
    return int(round(used / quota * 100)) if quota else 0


def _bar(used: int, quota: int) -> str:
    filled = min(10, max(0, round(used / quota * 10))) if quota else 0
    return "▓" * filled + "░" * (10 - filled)


def _storage_lines(rep: dict) -> list[str]:
    """دو خط همیشه‌جلوی‌چشم پنل: باقی‌مانده دیتابیس و فایل‌ها از سقف ۵۰۰MB."""
    quota_mb = rep.get("quota_mb", 500)
    quota = int(rep.get("quota_bytes") or 0)
    lines = []
    db_bytes = rep.get("db_bytes")
    if db_bytes is None:
        lines.append(f"🗄 دیتابیس: نامشخص (سقف {quota_mb}MB)")
    else:
        lines.append(
            f"🗄 دیتابیس: {_fmt_bytes(db_bytes)} از {quota_mb}MB | "
            f"باقی‌مانده: {_fmt_bytes(rep.get('db_remaining_bytes'))} {_bar(int(db_bytes), quota)} {_pct(int(db_bytes), quota)}٪"
        )
    files_used = int(rep.get("files_used_bytes") or 0)
    lines.append(
        f"📁 فایل‌ها روی Volume: {_fmt_bytes(files_used)} از {quota_mb}MB | "
        f"باقی‌مانده: {_fmt_bytes(rep.get('files_remaining_bytes'))} {_bar(files_used, quota)} {_pct(files_used, quota)}٪"
    )
    return lines


def _render_storage_text(rep: dict) -> str:
    quota = int(rep.get("quota_bytes") or 0)
    lines = ["🗄 مدیریت دیتابیس و فضا", *_storage_lines(rep), ""]
    lines.append(f"• فایل محصولات: {_fmt_bytes(rep.get('products_bytes'))} ({rep.get('products_count', 0)} فایل)")
    lines.append(f"• عکس‌ها: {_fmt_bytes(rep.get('images_bytes'))} ({rep.get('images_count', 0)} فایل)")
    if rep.get("archives_count"):
        lines.append(f"• آرشیوهای سرد retention (داخل پوشه محصول): {_fmt_bytes(rep.get('archives_bytes'))} ({rep.get('archives_count', 0)} فایل)")
    if rep.get("other_bytes"):
        lines.append(f"• سایر فایل‌های Volume: {_fmt_bytes(rep.get('other_bytes'))}")
    if rep.get("fs_total_bytes"):
        lines.append(f"• دیسک Volume: آزاد {_fmt_bytes(rep.get('fs_free_bytes'))} از {_fmt_bytes(rep.get('fs_total_bytes'))}")
    total_rows = sum(int(v) for v in (rep.get("tables") or {}).values())
    lines.append(f"• مجموع ردیف جدول‌ها: {total_rows:,}")
    db_bytes = rep.get("db_bytes")
    if (db_bytes is not None and quota and int(db_bytes) > quota * 0.9) or int(rep.get("files_used_bytes") or 0) > quota * 0.9:
        lines.append("")
        lines.append("⚠️ فضا رو به اتمام است؛ قبل از پرشدن، بک‌آپ کامل بگیر و مهاجرت/ارتقا را برنامه‌ریزی کن.")
    return "\n".join(lines)


def _db_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬇️ دانلود بک‌آپ کامل", callback_data="db:full"),
         InlineKeyboardButton(text="⬇️ فقط دیتابیس", callback_data="db:only")],
        [InlineKeyboardButton(text="⬆️ بازیابی از فایل", callback_data="db:restore"),
         InlineKeyboardButton(text="📋 راهنمای سرور", callback_data="db:help")],
        [InlineKeyboardButton(text="🔄 بروزرسانی آمار", callback_data="db:refresh")],
        [InlineKeyboardButton(text="⬅️ بازگشت به پنل", callback_data="panel:home")],
    ])


def _restore_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ ادامه؛ فایل بک‌آپ را می‌فرستم", callback_data="db:restore_go")],
        [InlineKeyboardButton(text="✖️ انصراف", callback_data="db:restore_cancel")],
    ])


async def _safe_storage_report() -> dict | None:
    try:
        return await storage_report()
    except Exception:  # noqa: BLE001 - آمار فضا نباید بازشدن پنل را بکشد
        log.warning("storage report failed", exc_info=True)
        return None


@router.message(Command("panel"))
@router.message(F.text == BTN_PANEL)
async def open_panel(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    text = "🛠 پنل مدیریت"
    rep = await _safe_storage_report()
    if rep:
        text += "\n" + "\n".join(_storage_lines(rep))
    await message.answer(text, reply_markup=panel_keyboard())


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


@router.message(F.text == BTN_DATABASE)
async def show_database(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    rep = await _safe_storage_report()
    text = _render_storage_text(rep) if rep else "🗄 مدیریت دیتابیس و فضا\nآمار فضا موقتاً در دسترس نیست."
    await message.answer(text, reply_markup=_db_keyboard())


@router.callback_query(F.data == "panel:home")
async def panel_home(cb: CallbackQuery, state: FSMContext) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer("این بخش فقط برای مالک است.", show_alert=True)
        return
    await state.clear()
    text = "🛠 پنل مدیریت"
    rep = await _safe_storage_report()
    if rep:
        text += "\n" + "\n".join(_storage_lines(rep))
    await cb.message.answer(text, reply_markup=panel_keyboard())
    await cb.answer()


@router.callback_query(F.data.startswith("db:"))
async def db_action(cb: CallbackQuery, state: FSMContext) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer("این بخش فقط برای مالک است.", show_alert=True)
        return
    data = cb.data or ""
    if data == "db:refresh":
        rep = await _safe_storage_report()
        text = _render_storage_text(rep) if rep else "🗄 مدیریت دیتابیس و فضا\nآمار فضا موقتاً در دسترس نیست."
        await cb.message.answer(text, reply_markup=_db_keyboard())
        await cb.answer("آمار به‌روزرسانی شد")
        return
    if data in ("db:full", "db:only"):
        include_files = data == "db:full"
        label = "کامل (دیتابیس + فایل‌ها)" if include_files else "فقط دیتابیس"
        await cb.answer(f"در حال ساخت بک‌آپ {label}...")
        try:
            result = await run_backup_once(cb.bot, cb.from_user.id, include_files=include_files)
        except Exception:  # noqa: BLE001 - خطای بک‌آپ باید به مالک نشان داده شود
            log.exception("manual backup from db panel failed")
            await cb.message.answer("⚠️ بک‌آپ ناموفق بود؛ لاگ سرور را بررسی کنید.")
            return
        if result.get("sent"):
            extra = f"⚠️ فایل مفقود: {len(result.get('missing') or [])}\n" if result.get("missing") else ""
            await cb.message.answer(
                f"✅ بک‌آپ {label} ارسال شد ({result.get('parts', 0)} تکه).\n{extra}"
                "آن را روی سیستم خودت دانلود و نگه دار.",
                reply_markup=_db_keyboard(),
            )
        else:
            await cb.message.answer("⚠️ بک‌آپ ارسال نشد؛ احتمالاً BACKUP_ENCRYPTION_KEY تنظیم نیست.", reply_markup=_db_keyboard())
        return
    if data == "db:restore":
        if await database_has_any_data():
            await cb.message.answer(_RESTORE_BLOCKED, reply_markup=_db_keyboard())
            await cb.answer("دیتابیس خالی نیست", show_alert=True)
            return
        await state.set_state(DbRestore.confirming)
        await cb.message.answer(
            "⬆️ بازیابی از فایل بک‌آپ\n\n"
            "دیتابیس فعلی خالی است و بازیابی روی آن انجام می‌شود. برای اینکه هیچ داده‌ای گم نشود:\n"
            "• فقط فایل بک‌آپ کامل (دیتابیس + فایل‌ها) بفرست؛\n"
            "• اگر فایلی از محصول داخل بک‌آپ یا روی Volume نباشد، بازیابی قبل از شروع متوقف می‌شود؛\n"
            "• فایل یک‌تکه تا ۲۰MB در تلگرام قابل ارسال است؛ بزرگ‌تر را با راهنمای سرور بازیابی کن.\n\n"
            "ادامه می‌دهی؟",
            reply_markup=_restore_confirm_keyboard(),
        )
        await cb.answer()
        return
    if data == "db:restore_go":
        if await database_has_any_data():
            await state.clear()
            await cb.message.answer(_RESTORE_BLOCKED, reply_markup=_db_keyboard())
            await cb.answer("دیتابیس خالی نیست", show_alert=True)
            return
        await state.set_state(DbRestore.waiting_file)
        await cb.message.answer(
            "📤 حالا فایل بک‌آپ را همین‌جا بفرست:\n"
            "• فایل کامل یک‌تکه: shop-backup-....tar.gz\n"
            "• یا نسخه رمزشده یک‌تکه: shop-backup-....tar.gz.enc\n"
            "فایل‌های تکه‌تکه (.part...) را در تلگرام نمی‌شود چسباند؛ برای آن‌ها از «راهنمای سرور» استفاده کن.",
        )
        await cb.answer()
        return
    if data == "db:restore_cancel":
        await state.clear()
        rep = await _safe_storage_report()
        text = _render_storage_text(rep) if rep else "🗄 مدیریت دیتابیس و فضا\nآمار فضا موقتاً در دسترس نیست."
        await cb.message.answer(text, reply_markup=_db_keyboard())
        await cb.answer("بازیابی لغو شد")
        return
    if data == "db:help":
        await cb.message.answer(_RESTORE_HELP, reply_markup=_db_keyboard())
        await cb.answer()
        return
    await cb.answer("دکمه ناشناخته است.")


@router.message(DbRestore.waiting_file, F.document)
async def receive_db_restore_file(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    await state.clear()  # هر تلاش یک بار مصرف است؛ مالک می‌تواند دوباره از پنل شروع کند
    doc = message.document
    if doc is None:
        return
    if doc.file_size and doc.file_size > RESTORE_MAX_BYTES:
        await message.answer(
            "⚠️ این فایل از سقف ارسال به بات (۲۰MB) بزرگ‌تر است و بازیابی متوقف شد.\n"
            "برای مهاجرت، همین فایل را با راهنمای سرور روی دیتابیس خالی بازیابی کن.",
            reply_markup=_db_keyboard(),
        )
        return
    tmpdir = tempfile.mkdtemp(prefix="db_restore_")
    try:
        if await database_has_any_data():
            await message.answer(_RESTORE_BLOCKED, reply_markup=_db_keyboard())
            return
        raw_name = Path(doc.file_name or "backup.bin").name
        lower = raw_name.lower()
        if lower.endswith(".tar.gz.enc"):
            suffix = ".tar.gz.enc"
        elif lower.endswith(".tar.gz"):
            suffix = ".tar.gz"
        else:
            await message.answer(
                "⚠️ فقط فایل بک‌آپ یک‌تکه با پسوند .tar.gz یا .tar.gz.enc قبول می‌شود.\n"
                "فایل‌های .part را با راهنمای سرور بچسبان و بازیابی کن.",
                reply_markup=_db_keyboard(),
            )
            return
        src = Path(tmpdir) / f"upload{suffix}"
        await message.bot.download(doc, destination=src)
        if suffix == ".tar.gz.enc":
            key = backup_key()
            if key is None:
                await message.answer("⚠️ BACKUP_ENCRYPTION_KEY تنظیم نیست؛ فایل رمزشده باز نشد.", reply_markup=_db_keyboard())
                return
            tar_path = Path(tmpdir) / "upload.tar.gz"
            await asyncio.to_thread(decrypt_file, src, tar_path, key)
        else:
            tar_path = src
        missing = await asyncio.to_thread(missing_backup_files, tar_path)
        if missing:
            await message.answer(
                "⛔ بازیابی متوقف شد؛ این بک‌آپ کامل نیست و شروعش باعث گم‌شدن فایل می‌شد:\n"
                f"تعداد فایل مفقود: {len(missing)}\n"
                + "\n".join(f"• {m}" for m in missing[:10])
                + "\n\nبک‌آپ کامل بگیر (دکمه دانلود بک‌آپ کامل) و همان را بفرست.",
                reply_markup=_db_keyboard(),
            )
            return
        counts = await restore_archive(tar_path)
        total_rows = sum(int(v) for v in counts.values())
        lines = [
            "✅ بازیابی انجام شد.",
            f"• مجموع ردیف‌های برگردانده‌شده: {total_rows:,}",
            f"• محصولات: {counts.get('products', 0)}",
        ]
        rep = await _safe_storage_report()
        if rep:
            lines.append("")
            lines.extend(_storage_lines(rep))
        await message.answer("\n".join(lines), reply_markup=_db_keyboard())
    except Exception:  # noqa: BLE001 - مالک باید بفهمد بازیابی انجام نشده است
        log.exception("db restore from telegram failed")
        await message.answer(
            "⚠️ بازیابی انجام نشد و دیتابیس دست‌نخورده ماند.\n"
            "علت می‌تواند خراب‌بودن فایل، تکه‌تکه‌بودن آن یا ناسازگاری نسخه باشد؛ لاگ سرور را بررسی کنید.",
            reply_markup=_db_keyboard(),
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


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

    rep = await _safe_storage_report()
    if rep:
        lines.extend(_storage_lines(rep))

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


def _pct_text(num: int, den: int) -> str:
    return f"{num / den * 100:.1f}٪" if den else "—"


async def build_metrics_report(now: int | None = None) -> str:
    """گزارش قیف ۷ روز گذشته: رویدادهای analytics + فاکتور/تیکت/AI از همان دیتابیس.

    North Star (از نقشه مسیر): سفارش‌های تحویل‌شده بدون اصطکاک ÷ فاکتورهای ساخته‌شده.
    تیکت به فاکتور مستقیم وصل نیست، پس «بدون تیکت» با تیکت‌های بازه تقریب زده می‌شود.
    """
    now = now_ts() if now is None else int(now)
    since = now - 7 * 86_400
    async with get_session() as s:
        event_rows = (await s.execute(
            select(AnalyticsEvent.event_name, func.count(AnalyticsEvent.id))
            .where(AnalyticsEvent.created_at >= since)
            .group_by(AnalyticsEvent.event_name)
        )).all()
        invoices_created = (await s.execute(
            select(func.count(Invoice.id)).where(Invoice.created_at >= since)
        )).scalar_one()
        paid_at = func.coalesce(Invoice.paid_at, Invoice.created_at)
        delivered = (await s.execute(
            select(func.count(Invoice.id)).where(
                Invoice.status == "PAID", Invoice.delivered_at.is_not(None), paid_at >= since)
        )).scalar_one()
        expired = (await s.execute(
            select(func.count(Invoice.id)).where(Invoice.status == "EXPIRED", Invoice.created_at >= since)
        )).scalar_one()
        issues = (await s.execute(
            select(func.count(PaymentIssue.id)).where(PaymentIssue.created_at >= since)
        )).scalar_one()
        ai_cost_micro = (await s.execute(
            select(func.coalesce(func.sum(AiUsage.cost_micro), 0)).where(AiUsage.updated_at >= since)
        )).scalar_one()
        underpaid_waiting = (await s.execute(
            select(func.count(Invoice.id)).where(Invoice.status == "UNDERPAID")
        )).scalar_one()
        created_by_product = {
            int(pid): int(cnt) for pid, cnt in (await s.execute(
                select(Invoice.product_id, func.count(Invoice.id))
                .where(Invoice.created_at >= since, Invoice.product_id.is_not(None))
                .group_by(Invoice.product_id))).all() if pid is not None
        }
        delivered_by_product = {
            int(pid): int(cnt) for pid, cnt in (await s.execute(
                select(Invoice.product_id, func.count(Invoice.id))
                .where(Invoice.status == "PAID", Invoice.delivered_at.is_not(None),
                       Invoice.delivered_at >= since, Invoice.product_id.is_not(None))
                .group_by(Invoice.product_id))).all() if pid is not None
        }
        views_by_product = {
            int(pid): int(cnt) for pid, cnt in (await s.execute(
                select(AnalyticsEvent.product_id, func.count(AnalyticsEvent.id))
                .where(AnalyticsEvent.event_name == "product_view",
                       AnalyticsEvent.created_at >= since, AnalyticsEvent.product_id.is_not(None))
                .group_by(AnalyticsEvent.product_id))).all() if pid is not None
        }
        product_names: dict[int, str] = {}
        _pids = set(created_by_product) | set(delivered_by_product) | set(views_by_product)
        if _pids:
            for _p in (await s.execute(select(Product).where(Product.id.in_(_pids)))).scalars().all():
                product_names[_p.id] = _p.name
    events = {str(name): int(cnt) for name, cnt in event_rows}
    starts = events.get("start", 0)
    views = events.get("product_view", 0)
    tx_ok = events.get("tx_submitted", 0)
    tickets = events.get("ticket_created", 0)
    completed_fb = events.get("order_completed", 0)
    zero_touch = max(0, int(delivered) - int(issues))
    ai_usd = int(ai_cost_micro) / 1_000_000
    lines = [
        "📈 گزارش قیف فروش — ۷ روز گذشته",
        "",
        f"👥 شروع (/start): {starts}",
        f"👀 مشاهده محصول: {views} ({_pct_text(views, starts)} از شروع)",
        f"🧾 فاکتور ساخته‌شده: {int(invoices_created)} ({_pct_text(int(invoices_created), views)} از مشاهده‌ها)",
        f"🔗 هش ثبت و تشخیص‌شده: {tx_ok} ({_pct_text(tx_ok, int(invoices_created))} از فاکتورها)",
        f"✅ تحویل موفق: {int(delivered)} ({_pct_text(int(delivered), tx_ok)} از هش‌ها)",
        "",
        "🎯 North Star — تحویل بدون اصطکاک ÷ فاکتور:",
        f"{_pct_text(zero_touch, int(invoices_created))}  ({zero_touch} از {int(invoices_created)})",
        "",
        "🚨 اصطکاک و نگهبان‌ها:",
        f"• فاکتور منقضی: {int(expired)}",
        f"• مشکل پرداخت ثبت‌شده: {int(issues)}",
        f"• تیکت تازه: {tickets} ({_pct_text(tickets, int(delivered))} نسبت به تحویل موفق)",
        f"• هزینه AI: ${ai_usd:.2f}" + (f" (به‌ازای هر تحویل: ${ai_usd / int(delivered):.3f})" if delivered else ""),
        f"• بازخورد: 👍 {events.get('feedback_up', 0)} / 👎 {events.get('feedback_down', 0)}",
        f"• پیگیری ۲۴ ساعته: ارسال‌شده {events.get('follow_up_sent', 0)} (بلاک‌کرده‌ها: {events.get('follow_up_blocked', 0)})؛ پیگیری ۷۲ ساعته: {events.get('follow_up72_sent', 0)}",
        f"• پرداخت ناقص در انتظار مالک (همین حالا): {int(underpaid_waiting)}",
        f"• نظر خریداران ثبت‌شده: {events.get('testimonial', 0)} متن",
        f"• سؤال AI: {events.get('ai_asked', 0)} پیام (بازشدن از محصول: {events.get('ai_product_opened', 0)}؛ تکمیل تحویل ثبت‌شده: {completed_fb})",
        f"• کوپن مصرف‌شده: {events.get('coupon_redeemed', 0)}",
    ]
    if delivered_by_product or created_by_product:
        lines.append("")
        lines.append("📊 عملکرد محصولات (۷ روز):")
        top = sorted(set(delivered_by_product) | set(created_by_product),
                     key=lambda pid: (-delivered_by_product.get(pid, 0), pid))[:5]
        for pid in top:
            views = views_by_product.get(pid, 0)
            lines.append(
                f"• {product_names.get(pid, f'#{pid}')}: 👁 {views} 🧾 {created_by_product.get(pid, 0)} "
                f"✅ {delivered_by_product.get(pid, 0)} (مشاهده→تحویل {_pct_text(delivered_by_product.get(pid, 0), views)})")
    rep = await _safe_storage_report()
    if rep and int(rep.get("files_used_bytes") or 0) > 300_000_000:
        lines.append(f"⚠️ حجم فایل‌های Volume از هشدار 300MB گذشت: {_fmt_bytes(rep.get('files_used_bytes'))}")
    return "\n".join(lines)


@router.message(Command("metrics"))
@router.message(F.text == BTN_METRICS)
async def cmd_metrics(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    await message.answer(await build_metrics_report(), reply_markup=panel_keyboard())


@router.callback_query(F.data.startswith("upa:"))
async def on_underpaid_decision(cb: CallbackQuery) -> None:
    """تصمیم مالک برای پرداخت ناقص (UNDERPAID): تأیید → PAID و تحویل از صف عادی ورکر؛ رد → EXPIRED.

    تغییر وضعیت با UPDATE شرطی روی UNDERPAID انجام می‌شود تا دابل‌کلیک/رقابت دو نمونه
    هرگز تحویل دوبل نسازد. در رد، مصرف تراکنش آزاد می‌شود تا همان هش جای دیگری قابل بررسی باشد.
    """
    if not is_owner(cb.from_user.id):
        await cb.answer(DENIED, show_alert=True)
        return
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("a", "r") or not parts[2].isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    approve = parts[1] == "a"
    inv_id = int(parts[2])
    now = now_ts()
    async with get_session() as s:
        inv = await s.get(Invoice, inv_id)
        if inv is None:
            await cb.answer("سفارش پیدا نشد.", show_alert=True)
            return
        user_id, tracking, msg_id = inv.user_id, inv.tracking_code, inv.status_message_id
        kind = "UNDERPAID_APPROVED" if approve else "UNDERPAID_REJECTED"
        values = {"status": "PAID" if approve else "EXPIRED", "status_message_id": None}
        if approve:
            values["paid_at"] = now
        res = await s.execute(
            update(Invoice).where(Invoice.id == inv_id, Invoice.status == "UNDERPAID").values(**values))
        if res.rowcount != 1:
            await cb.answer("این سفارش دیگر در انتظار بررسی نیست.", show_alert=True)
            return
        if not approve:
            await s.execute(delete(ConsumedTransfer).where(ConsumedTransfer.invoice_id == inv_id))
        await s.execute(
            update(PaymentIssue).where(
                PaymentIssue.invoice_id == inv_id,
                PaymentIssue.reason == "UNDERPAID",
                PaymentIssue.status == "OPEN",
            ).values(status="RESOLVED"))
        record_event(s, inv_id, kind, f"owner={cb.from_user.id}", now)
        if approve:
            await redeem_coupon(s, inv, now)  # مصرف قطعی کوپن روی همین گذار به PAID
        s.add(AnalyticsEvent(
            user_id=user_id,
            event_name="underpaid_approved" if approve else "underpaid_rejected",
            product_id=inv.product_id, invoice_id=inv_id,
            detail=f"owner={cb.from_user.id}", created_at=now))
        await s.commit()
    if msg_id:
        if approve:
            buyer_text = "✅ پرداخت شما تأیید شد؛ فایل در پیام بعدی ارسال می‌شود."
            buyer_markup = None
        else:
            buyer_text = (
                "⚠️ پس از بررسی، مبلغ دریافتی کمتر از مبلغ فاکتور بود و این سفارش تأیید نشد.\n"
                "برای پیگیری واریز انجام‌شده با کد پیگیری خود از دکمه زیر به پشتیبانی پیام دهید."
                + (f"\n🔖 کد پیگیری: {tracking}" if tracking else ""))
            buyer_markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🆘 گفتگو با پشتیبانی", callback_data=f"iss:{inv_id}")]])
        try:
            await cb.bot.edit_message_text(chat_id=user_id, message_id=msg_id, text=buyer_text,
                                           reply_markup=buyer_markup)
        except Exception:  # noqa: BLE001 - پیام خریدار بهترین تلاش است؛ وضعیت دیتابیس قطعی است
            pass
    try:
        await cb.message.edit_text(
            "✅ پرداخت ناقص تأیید شد؛ فایل برای خریدار در صف ارسال قرار گرفت." if approve
            else "❌ پرداخت ناقص رد شد؛ خریدار برای پیگیری به پشتیبانی هدایت شد.")
    except Exception:  # noqa: BLE001
        pass
    await cb.answer("تأیید شد؛ فایل ارسال می‌شود." if approve else "رد شد؛ خریدار هدایت شد.", show_alert=True)


async def _weekly_report_decision(now: int) -> str:
    """«send» یعنی شنبه ساعت ۱۰ به وقت فروشگاه و فعالیت هست و هنوز نفرستاده‌ایم؛ «silent» یعنی فعالیت نیست؛ «skip» یعنی نه وقتش است نه لازم است."""
    local = to_local(now)
    if local.weekday() != 5 or local.hour != 10:  # شنبه، ساعت ۱۰ (همه ساعت‌های نمایش فروشگاه UTC است)
        return "skip"
    today = local.date().isoformat()
    async with get_session() as s:
        checked = (await s.execute(
            select(AnalyticsEvent.id).where(
                AnalyticsEvent.event_name.in_(["weekly_report_sent", "weekly_report_silent"]),
                AnalyticsEvent.detail == today).limit(1))).first()
        if checked is not None:
            return "skip"
        activity = (await s.execute(
            select(func.count(Invoice.id)).where(Invoice.created_at >= now - 7 * 86_400))).scalar_one()
    return "send" if int(activity) > 0 else "silent"


async def run_weekly_report_loop(bot, interval: int = 3600) -> None:
    """گزارش هفتگی خودکار مالک: فقط شنبه‌ها ساعت ۱۰، فقط اگر فعالیتی بوده، هفته‌ای یک بار."""
    oid = owner_id()
    if oid is None:
        log.info("weekly report loop disabled (no owner id)")
        return
    log.info("weekly report loop starting (Saturday 10:00 shop time, hourly checks)")
    while True:
        try:
            now = now_ts()
            decision = await _weekly_report_decision(now)
            if decision != "skip":
                today = to_local(now).date().isoformat()
                event_name = "weekly_report_silent"
                if decision == "send":
                    try:
                        await bot.send_message(oid, await build_metrics_report(now=now))
                        event_name = "weekly_report_sent"
                    except Exception:  # noqa: BLE001 - هفته‌ی بعد دوباره تلاش می‌شود
                        log.exception("weekly report send failed")
                        event_name = ""
                if event_name:
                    async with get_session() as s:
                        s.add(AnalyticsEvent(user_id=oid, event_name=event_name, invoice_id=None,
                                             detail=today, created_at=now))
                        await s.commit()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - گزارش نباید پروسه را بخوابد
            log.exception("weekly report cycle failed")
        await asyncio.sleep(interval)


# ---------- مدیریت دسته‌ها (پنل مالک) ----------

async def _cat_admin_rows() -> list[tuple[int, str, str | None, int, bool, int]]:
    """(id، نام، آیکن، sort_order، فعال، شمارش محصول) به ترتیب نمایش."""
    async with get_session() as s:
        cats = list((await s.execute(
            select(Category).order_by(Category.sort_order, Category.id))).scalars().all())
        counts: dict[int, int] = {}
        for cid, cnt in (await s.execute(
                select(Product.category_id, func.count(Product.id))
                .where(Product.category_id.is_not(None)).group_by(Product.category_id))).all():
            if cid is not None:
                counts[int(cid)] = int(cnt)
    return [(c.id, c.name, c.icon, int(c.sort_order or 0), bool(c.is_active), counts.get(c.id, 0)) for c in cats]


def _cat_list_text(rows) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["📁 مدیریت دسته‌ها\n"]
    if not rows:
        lines.append("هنوز دسته‌ای ثبت نشده است.")
    kb_rows = []
    for cid, name, icon, _order, active, cnt in rows:
        lines.append(f"{'🟢' if active else '⚪'} {icon or '📁'} {name} — {cnt} محصول")
        kb_rows.append([InlineKeyboardButton(
            text=f"{icon or '📁'} {name[:28]}", callback_data=f"catm:view:{cid}")])
    kb_rows.append([InlineKeyboardButton(text="➕ دسته تازه", callback_data="catm:new")])
    kb_rows.append([InlineKeyboardButton(text="⬅️ بازگشت به پنل", callback_data="panel:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


def _cat_view_text(row) -> tuple[str, InlineKeyboardMarkup]:
    cid, name, icon, order, active, cnt = row
    text = (f"📁 {icon or '📁'} {name}\n"
            f"▫️ محصولات: {cnt}\n"
            f"▫️ وضعیت نمایش در فروشگاه: {'🟢 فعال' if active else '⚪ پنهان'}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔼 بالا", callback_data=f"catm:up:{cid}"),
         InlineKeyboardButton(text="🔽 پایین", callback_data=f"catm:down:{cid}")],
        [InlineKeyboardButton(text="✏️ تغییر نام", callback_data=f"catm:rename:{cid}"),
         InlineKeyboardButton(text="🖼 آیکن", callback_data=f"catm:icon:{cid}")],
        [InlineKeyboardButton(text="👁 پنهان/نمایش", callback_data=f"catm:toggle:{cid}"),
         InlineKeyboardButton(text="🗑 حذف", callback_data=f"catm:del:{cid}")],
        [InlineKeyboardButton(text="⬅️ همه دسته‌ها", callback_data="catm:list")],
    ])
    return text, kb


async def _show_cat_list(message) -> None:
    text, kb = _cat_list_text(await _cat_admin_rows())
    await message.answer(text, reply_markup=kb)


@router.message(F.text == BTN_CATEGORIES)
async def cmd_categories(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    await _show_cat_list(message)


async def _cat_move(cat_id: int, delta: int) -> bool:
    rows = await _cat_admin_rows()
    ids = [r[0] for r in rows]
    if cat_id not in ids:
        return False
    idx = ids.index(cat_id)
    nxt = idx + delta
    if nxt < 0 or nxt >= len(ids):
        return False
    ids[idx], ids[nxt] = ids[nxt], ids[idx]
    async with get_session() as s:
        for pos, cid in enumerate(ids):
            cat = await s.get(Category, cid)
            if cat is not None:
                cat.sort_order = pos * 10
        await s.commit()
    return True


@router.callback_query(F.data.startswith("catm:"))
async def on_cat_admin(cb: CallbackQuery, state: FSMContext) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer(DENIED, show_alert=True)
        return
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    cat_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    await cb.answer()
    if action == "list":
        text, kb = _cat_list_text(await _cat_admin_rows())
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)
        return
    if action == "new":
        await state.set_state(CatAdmin.waiting_text)
        await state.update_data(cat_action="new_name")
        await cb.message.answer("نام دسته تازه را بنویسید (برای لغو /cancel):")
        return
    if cat_id is None:
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    rows = await _cat_admin_rows()
    row = next((r for r in rows if r[0] == cat_id), None)
    if row is None:
        await cb.answer("این دسته وجود ندارد.", show_alert=True)
        return
    if action in ("up", "down"):
        await _cat_move(cat_id, -1 if action == "up" else 1)
        text, kb = _cat_list_text(await _cat_admin_rows())
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)
        return
    if action == "toggle":
        async with get_session() as s:
            cat = await s.get(Category, cat_id)
            if cat is not None:
                cat.is_active = not bool(cat.is_active)
                await s.commit()
        rows = await _cat_admin_rows()
        row = next(r for r in rows if r[0] == cat_id)
        text, kb = _cat_view_text(row)
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)
        return
    if action == "del":
        if row[5] > 0:
            await cb.answer("این دسته محصول دارد و حذف نمی‌شود؛ اول محصولاتش را جابه‌جا کنید.", show_alert=True)
            return
        async with get_session() as s:
            cat = await s.get(Category, cat_id)
            if cat is not None:
                await s.delete(cat)
                await s.commit()
        text, kb = _cat_list_text(await _cat_admin_rows())
        await cb.message.answer(f"🗑 دسته «{row[1]}» حذف شد.")
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)
        return
    if action == "rename":
        await state.set_state(CatAdmin.waiting_text)
        await state.update_data(cat_action="rename", cat_id=cat_id)
        await cb.message.answer("نام تازه دسته را بنویسید (برای لغو /cancel):")
        return
    if action == "icon":
        await state.set_state(CatAdmin.waiting_text)
        await state.update_data(cat_action="icon", cat_id=cat_id)
        await cb.message.answer("آیکن ایموجی را بفرستید (یا «-» برای حذف آیکن):")
        return
    if action == "view":
        text, kb = _cat_view_text(row)
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)


@router.message(CatAdmin.waiting_text, F.text)
async def on_cat_text(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    action = data.get("cat_action")
    text_in = (message.text or "").strip()
    if action == "new_name":
        if not text_in or len(text_in) > 100:
            await message.answer("نام دسته باید بین ۱ تا ۱۰۰ نویسه باشد. دوباره بفرستید یا /cancel.")
            return
        async with get_session() as s:
            exists = (await s.execute(select(Category.id).where(Category.name == text_in).limit(1))).first()
            if exists is not None:
                await message.answer("دسته‌ای با این نام هست. نامی دیگر بفرستید یا /cancel.")
                return
            max_order = (await s.execute(select(func.max(Category.sort_order)))).scalar_one()
            cat = Category(name=text_in, sort_order=(int(max_order or 0) + 10), is_active=True)
            s.add(cat)
            await s.flush()
            cat_id = cat.id
            await s.commit()
        await state.update_data(cat_action="new_icon", cat_id=cat_id)
        await message.answer(f"📁 دسته «{text_in}» ساخته شد.\nحالا آیکن ایموجی را بفرستید (یا «-»):")
        return
    cat_id = data.get("cat_id")
    if not isinstance(cat_id, int):
        await state.clear()
        return
    if action == "rename":
        if not text_in or len(text_in) > 100:
            await message.answer("نام باید بین ۱ تا ۱۰۰ نویسه باشد. دوباره بفرستید یا /cancel.")
            return
        async with get_session() as s:
            exists = (await s.execute(
                select(Category.id).where(Category.name == text_in, Category.id != cat_id).limit(1))).first()
            if exists is not None:
                await message.answer("دسته‌ای با این نام هست. نامی دیگر بفرستید یا /cancel.")
                return
            cat = await s.get(Category, cat_id)
            if cat is not None:
                cat.name = text_in
                await s.commit()
        await state.clear()
        rows = await _cat_admin_rows()
        row = next((r for r in rows if r[0] == cat_id), None)
        if row:
            text, kb = _cat_view_text(row)
            await message.answer(text, reply_markup=kb)
        return
    if action in ("icon", "new_icon"):
        icon = None if text_in == "-" else text_in
        if icon is not None and len(icon) > 8:
            await message.answer("آیکن باید حداکثر چند نویسه باشد. دوباره بفرستید یا /cancel.")
            return
        async with get_session() as s:
            cat = await s.get(Category, cat_id)
            if cat is not None:
                cat.icon = icon
                await s.commit()
        await state.clear()
        rows = await _cat_admin_rows()
        row = next((r for r in rows if r[0] == cat_id), None)
        if row:
            text, kb = _cat_view_text(row)
            await message.answer(text, reply_markup=kb)
        else:
            await _show_cat_list(message)


# ---------- کدهای تخفیف (پنل مالک) ----------

def _coupon_desc(c: Coupon) -> str:
    if c.discount_type == "PERCENT":
        return f"{int(c.discount_value)}٪ تخفیف"
    return f"{format_micro(int(c.discount_value))} USDT تخفیف"


def _coupon_expires_text(c: Coupon) -> str:
    return fmt_local(int(c.expires_at)) if c.expires_at else "بدون انقضا"


async def _coupon_list_text() -> tuple[str, InlineKeyboardMarkup]:
    async with get_session() as s:
        rows = list((await s.execute(
            select(Coupon).order_by(Coupon.id.desc()).limit(20))).scalars().all())
        plan = [(c.id, c.code, c.discount_type, int(c.discount_value), c.max_uses,
                 int(c.used_count or 0), c.expires_at, bool(c.is_active)) for c in rows]
    lines = ["🏷 کدهای تخفیف\n"]
    kb_rows = []
    for cid, code, dtype, value, max_uses, used, expires, active in plan:
        desc = f"{value}٪" if dtype == "PERCENT" else f"{format_micro(value)} USDT"
        exp = fmt_local(int(expires)) if expires else "بدون انقضا"
        lines.append(f"{'🟢' if active else '⚪'} {code} — {desc} | مصرف {used}/{max_uses if max_uses is not None else '∞'} | انقضا: {exp}")
        kb_rows.append([InlineKeyboardButton(
            text=f"{'غیرفعال کن' if active else 'فعال کن'}: {code[:20]}",
            callback_data=f"cpn:toggle:{cid}")])
    if not plan:
        lines.append("هنوز کدی ساخته نشده است.")
    kb_rows.append([InlineKeyboardButton(text="➕ ساخت کد تازه", callback_data="cpn:new")])
    kb_rows.append([InlineKeyboardButton(text="⬅️ بازگشت به پنل", callback_data="panel:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


@router.message(F.text == BTN_COUPONS)
async def cmd_coupons(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    text, kb = await _coupon_list_text()
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("cpn:"))
async def on_coupon_admin(cb: CallbackQuery, state: FSMContext) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer(DENIED, show_alert=True)
        return
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    await cb.answer()
    if action == "toggle" and len(parts) == 3 and parts[2].isdigit():
        async with get_session() as s:
            coupon = await s.get(Coupon, int(parts[2]))
            if coupon is not None:
                coupon.is_active = not bool(coupon.is_active)
                await s.commit()
        text, kb = await _coupon_list_text()
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)
        return
    if action == "new":
        await state.set_state(CpnAdmin.waiting_code)
        await state.update_data(cpn_code=None, cpn_type=None, cpn_value=None,
                                cpn_max_uses=None, cpn_expiry_days=None)
        await cb.message.answer("کد تخفیف را بنویسید (حروف و عدد، مثلاً SPRING20):")
        return
    if action == "type" and len(parts) == 3 and parts[2] in ("P", "F"):
        if await state.get_state() != CpnAdmin.waiting_type.state:
            await cb.answer("مرحله درست نیست؛ از اول شروع کنید.", show_alert=True)
            return
        await state.update_data(cpn_type="PERCENT" if parts[2] == "P" else "FIXED")
        await state.set_state(CpnAdmin.waiting_value)
        await cb.message.answer(
            "مقدار تخفیف را بنویسید:" + (" درصد صحیح بین ۱ تا ۹۰ (مثلاً 20)" if parts[2] == "P"
                                       else " مبلغ به USDT (مثلاً 2.5)"))
        return
    if action == "confirm":
        data = await state.get_data()
        if data.get("cpn_code") is None or data.get("cpn_type") is None or data.get("cpn_value") is None:
            await cb.answer("اطلاعات ناقص است؛ از اول شروع کنید.", show_alert=True)
            return
        now = now_ts()
        expiry_days = data.get("cpn_expiry_days") or 0
        async with get_session() as s:
            s.add(Coupon(
                code=data["cpn_code"], discount_type=data["cpn_type"],
                discount_value=int(data["cpn_value"]),
                max_uses=data.get("cpn_max_uses"),
                expires_at=(now + int(expiry_days) * 86_400) if expiry_days else None,
                is_active=True, created_at=now))
            await s.commit()
        await state.clear()
        text, kb = await _coupon_list_text()
        await cb.message.answer(f"🏷 کد «{data['cpn_code']}» ساخته شد.")
        await cb.message.answer(text, reply_markup=kb)
        return
    if action == "cancel":
        await state.clear()
        text, kb = await _coupon_list_text()
        await cb.message.answer("ساخت کد لغو شد.")
        await cb.message.answer(text, reply_markup=kb)


@router.message(CpnAdmin.waiting_code, F.text)
async def on_cpn_code(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear(); return
    import re as _re

    code = (message.text or "").strip().upper()
    if not _re.fullmatch(r"[A-Z0-9_-]{3,30}", code):
        await message.answer("کد باید ۳ تا ۳۰ نویسه از حروف انگلیسی، عدد، - یا _ باشد. دوباره بفرستید:")
        return
    async with get_session() as s:
        exists = (await s.execute(select(Coupon.id).where(Coupon.code == code).limit(1))).first()
    if exists is not None:
        await message.answer("این کد هست. کد دیگری بفرستید:")
        return
    await state.update_data(cpn_code=code)
    await state.set_state(CpnAdmin.waiting_type)
    await message.answer(
        f"🏷 کد: {code}\nنوع تخفیف را انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="درصدی ٪", callback_data="cpn:type:P"),
            InlineKeyboardButton(text="مبلغ ثابت USDT", callback_data="cpn:type:F"),
        ]]))


@router.message(CpnAdmin.waiting_value, F.text)
async def on_cpn_value(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear(); return
    data = await state.get_data()
    raw = (message.text or "").strip()
    try:
        if data.get("cpn_type") == "PERCENT":
            value = int(raw)
            if not 1 <= value <= 90:
                raise ValueError
        else:
            value = usdt_to_micro(raw)
            if value <= 0:
                raise ValueError
    except Exception:  # noqa: BLE001
        await message.answer("مقدار نامعتبر است. دوباره بفرستید:")
        return
    await state.update_data(cpn_value=value)
    await state.set_state(CpnAdmin.waiting_max_uses)
    await message.answer("سقف مصرف کل چقدر باشد؟ عدد بنویسید (۰ یعنی نامحدود):")


@router.message(CpnAdmin.waiting_max_uses, F.text)
async def on_cpn_max(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear(); return
    try:
        value = int((message.text or "").strip())
        if value < 0:
            raise ValueError
    except Exception:  # noqa: BLE001
        await message.answer("عدد نامعتبر است. دوباره بفرستید:")
        return
    await state.update_data(cpn_max_uses=(value or None))
    await state.set_state(CpnAdmin.waiting_expiry_days)
    await message.answer("انقضا چند روز دیگر باشد؟ عدد بنویسید (۰ یعنی بدون انقضا):")


@router.message(CpnAdmin.waiting_expiry_days, F.text)
async def on_cpn_expiry(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear(); return
    try:
        days = int((message.text or "").strip())
        if days < 0:
            raise ValueError
    except Exception:  # noqa: BLE001
        await message.answer("عدد نامعتبر است. دوباره بفرستید:")
        return
    data = await state.get_data()
    await state.update_data(cpn_expiry_days=days)
    desc = f"{data.get('cpn_value')}٪" if data.get("cpn_type") == "PERCENT" else f"{format_micro(int(data.get('cpn_value') or 0))} USDT"
    await message.answer(
        f"🏷 {data.get('cpn_code')} — {desc}\n"
        f"سقف مصرف: {data.get('cpn_max_uses') or 'نامحدود'} | انقضا: {days or 'بدون انقضا'} روز\n"
        "همین را بسازم؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ ساخت کد", callback_data="cpn:confirm"),
            InlineKeyboardButton(text="❌ لغو", callback_data="cpn:cancel"),
        ]]))


# ---------- مدریشن نظرات خریداران ----------

@router.callback_query(F.data.startswith("revmod:"))
async def on_review_moderation(cb: CallbackQuery) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer(DENIED, show_alert=True)
        return
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("a", "r") or not parts[2].isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    new_status = "APPROVED" if parts[1] == "a" else "REJECTED"
    async with get_session() as s:
        res = await s.execute(
            update(ProductReview).where(
                ProductReview.id == int(parts[2]), ProductReview.status == "PENDING")
            .values(status=new_status))
        await s.commit()
    if res.rowcount != 1:
        await cb.answer("این نظر قبلاً بررسی شده است.", show_alert=True)
        return
    await cb.answer("ثبت شد.", show_alert=True)
    try:
        await cb.message.edit_text(
            "✅ نظر تأیید و برای نمایش در کارت محصول منتشر شد." if new_status == "APPROVED"
            else "❌ نظر رد شد و نمایش داده نمی‌شود.")
    except Exception:  # noqa: BLE001
        pass


# ---------- پیام همگانی مالک (فاز C) ----------

async def _broadcast_view() -> tuple[str, InlineKeyboardMarkup]:
    async with get_session() as s:
        stmt = (select(BroadcastCampaign)
                .order_by(BroadcastCampaign.id.desc()).limit(5))
        rows = list((await s.execute(stmt)).scalars().all())
        plan = [(c.id, c.kind, c.status, int(c.total_count or 0), int(c.sent_count or 0),
                 int(c.blocked_count or 0), int(c.failed_count or 0)) for c in rows]
    labels = {"QUEUED": "در صف ⏳", "RUNNING": "در حال ارسال 📤", "DONE": "تمام شد ✅"}
    kinds = {"broadcast": "همگانی", "version_update": "اطلاع آپدیت نسخه"}
    lines = ["📣 پیام‌های همگانی تازه:\n"]
    if not plan:
        lines.append("هنوز پیامی ارسال نشده است.")
    for cid, kind, status, total, sent, blocked, failed in plan:
        lines.append(f"• #{cid} {kinds.get(kind, kind)} — {labels.get(status, status)} "
                     f"— موفق {sent} از {total} (بلاک {blocked}، ناموفق {failed})")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ پیام تازه", callback_data="bc:new")],
        [InlineKeyboardButton(text="⬅️ بازگشت به پنل", callback_data="panel:home")],
    ])
    return "\n".join(lines), kb


@router.message(F.text == BTN_BROADCAST)
async def cmd_broadcast(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer(DENIED, reply_markup=main_menu_keyboard(message.from_user.id))
        return
    text, kb = await _broadcast_view()
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("bc:"))
async def on_broadcast_admin(cb: CallbackQuery, state: FSMContext) -> None:
    if not is_owner(cb.from_user.id):
        await cb.answer(DENIED, show_alert=True)
        return
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    await cb.answer()
    if action == "list":
        text, kb = await _broadcast_view()
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(text, reply_markup=kb)
        return
    if action == "new":
        await state.set_state(BcastAdmin.waiting_text)
        await state.update_data(bc_text=None, bc_audience=None)
        await cb.message.answer("متن پیام همگانی را بنویسید (حداکثر ۴۰۰۰ نویسه؛ برای لغو /cancel):")
        return
    if action == "aud" and len(parts) == 3 and parts[2] in ("buyers", "all"):
        if await state.get_state() != BcastAdmin.waiting_confirm.state:
            await cb.answer("مرحله درست نیست؛ از «پیام تازه» شروع کنید.", show_alert=True)
            return
        data = await state.get_data()
        text_body = data.get("bc_text") or ""
        audience = parts[2]
        count = len(await audience_user_ids(audience))
        await state.update_data(bc_audience=audience)
        aud_label = "خریداران (خرید موفق)" if audience == "buyers" else "همه مشتریان ثبت‌شده"
        confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ ارسال در صف", callback_data="bc:confirm")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="bc:cancel")],
        ])
        preview = (f"📣 پیش‌نمایش:\n\n{text_body[:1000]}\n\n"
                   f"👥 مخاطب: {aud_label} — {count} نفر (بدون opt-outها)\n"
                   "ارسال با سقف حدود ۱۵ پیام در ثانیه انجام می‌شود.")
        try:
            await cb.message.edit_text(preview, reply_markup=confirm_kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(preview, reply_markup=confirm_kb)
        return
    if action == "confirm":
        if await state.get_state() != BcastAdmin.waiting_confirm.state:
            await cb.answer("مرحله درست نیست؛ از «پیام تازه» شروع کنید.", show_alert=True)
            return
        data = await state.get_data()
        text_body = (data.get("bc_text") or "").strip()
        audience = data.get("bc_audience")
        if not text_body or audience not in ("buyers", "all"):
            await cb.answer("متن یا مخاطب کامل نیست؛ از اول شروع کنید.", show_alert=True)
            return
        camp = await create_campaign(text_body, audience,
                                     created_by=int(cb.from_user.id or 0))
        await state.clear()
        _text, kb = await _broadcast_view()
        msg = (f"✅ در صف ارسال گذاشته شد: {camp.total_count} گیرنده "
               "(با سقف حدود ۱۵ پیام در ثانیه؛ پایانش را خبرتان می‌کنم).")
        try:
            await cb.message.edit_text(msg, reply_markup=kb)
        except Exception:  # noqa: BLE001
            await cb.message.answer(msg, reply_markup=kb)
        return
    if action == "cancel":
        await state.clear()
        await cb.message.answer("ساخته نشد؛ پیام همگانی لغو شد.")
        return
    await cb.answer("درخواست نامعتبر است.", show_alert=True)


@router.message(BcastAdmin.waiting_text)
async def on_bc_text(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id if message.from_user else None):
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("متن خالی است؛ یک متن بنویسید یا /cancel.")
        return
    if len(text) > 4000:
        await message.answer("متن از ۴۰۰۰ نویسه بیشتر است؛ کوتاه‌ترش کنید.")
        return
    await state.update_data(bc_text=text)
    await state.set_state(BcastAdmin.waiting_confirm)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👥 خریداران (خرید موفق)", callback_data="bc:aud:buyers")],
        [InlineKeyboardButton(text="🌐 همه مشتریان ثبت‌شده", callback_data="bc:aud:all")],
        [InlineKeyboardButton(text="❌ لغو", callback_data="bc:cancel")],
    ])
    await message.answer("مخاطب پیام را انتخاب کنید:", reply_markup=kb)


@router.callback_query(F.data == "bcopt:1")
async def on_broadcast_optout(cb: CallbackQuery) -> None:
    """دکمه‌ی «عدم دریافت» زیر پیام همگانی؛ برای هر کاربری فعال است (حفاظ مالک ندارد)."""
    if cb.from_user is not None:
        await opt_out_user(int(cb.from_user.id))
    await cb.answer("از پیام‌های تبلیغاتی کنار گذاشته شدید؛ خرید و پشتیبانی همچنان فعال است.",
                    show_alert=True)
