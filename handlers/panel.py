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

from database import AiUsage, AnalyticsEvent, SupportTicket, get_session
from handlers import support
from handlers.keyboards import (
    BTN_DATABASE,
    BTN_HEALTH,
    BTN_LOOKUP,
    BTN_METRICS,
    BTN_PANEL,
    BTN_TICKETS,
    BTN_TREASURY,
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
from payments.models import ConsumedTransfer, Invoice, PaymentIssue
from payments.timeline import record_event
from payments.networks import load_networks
from payments.rpc import METRICS
from payments.treasury import read_balances
from payments.usdt import format_micro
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
    ]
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
