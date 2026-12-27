"""حلقه‌ی پس‌زمینه‌ی پرداخت: اسکن شبکه‌ها، انقضا، و تحویل فایل بعد از PAID."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, or_, select, text

import database
from database import AnalyticsEvent, Product, get_session
from payments import catalog, storage
from payments.health import record_beat
from payments.models import Invoice
from payments.networks import Network, load_networks
from payments.rpc import RpcCircuitBreaker, RpcClient

try:
    import fcntl
except ImportError:  # ویندوز در توسعه لوکال؛ قفل فایلی فقط روی POSIX معنا دارد
    fcntl = None  # type: ignore[assignment]
from payments.service import settle_tick
from payments.timeline import record_event
from payments.usdt import format_micro, raw_to_micro
from timeutil import now_ts

log = logging.getLogger("payments")

MAX_DELIVERY_ATTEMPTS = 5


TELEGRAM_TEXT_LIMIT = 4096


class DeliveryError(RuntimeError):
    pass


_INSTANCE_LOCK_KEY = 72_727_272  # کلید advisory lock قفل تک‌اینستنس در PostgreSQL


class _InstanceLock:
    """قفل تک‌اینستنس پروسه‌ی پرداخت.

    روی PostgreSQL با pg_try_advisory_lock (بین هاست‌ها هم کار می‌کند و با مرگ
    اتصال خودبه‌خود آزاد می‌شود)؛ روی SQLite با flock روی فایل کنار دیتابیس.
    اگر گرفته نشود، حلقه تیک نمی‌زند تا دو نمونه همزمان تسویه/تحویل نکنند.
    """

    def __init__(self) -> None:
        self._conn = None
        self._fd: int | None = None

    async def acquire(self) -> bool:
        dialect = database.engine.dialect.name
        if dialect == "postgresql":
            conn = await database.engine.connect()
            got = (await conn.execute(
                text("SELECT pg_try_advisory_lock(:k)"), {"k": _INSTANCE_LOCK_KEY})).scalar_one()
            if got:
                self._conn = conn
                return True
            await conn.close()
            return False
        if dialect == "sqlite" and fcntl is not None:
            db_file = database.engine.url.database
            if not db_file or db_file == ":memory:":
                return True
            fd = os.open(f"{db_file}.lock", os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            self._fd = fd
            return True
        return True

    async def release(self) -> None:
        if self._conn is not None:
            try:
                await self._conn.execute(
                    text("SELECT pg_advisory_unlock(:k)"), {"k": _INSTANCE_LOCK_KEY})
            finally:
                await self._conn.close()
                self._conn = None
        if self._fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def _delivery_keyboard(invoice_id: int | None) -> InlineKeyboardMarkup | None:
    if invoice_id is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ راضی بودم", callback_data=f"fb:up:{invoice_id}"),
         InlineKeyboardButton(text="⚠️ مشکل داشتم", callback_data=f"fb:down:{invoice_id}")],
        [InlineKeyboardButton(text="❓ راهنمای باز کردن و شروع استفاده", callback_data=f"guide:{invoice_id}")],
    ])


_NEXT_STEPS = (
    "\n\n🚀 قدم بعدی:\n"
    "۱) فایل را دانلود و از حالت فشرده خارج کنید.\n"
    "۲) اگر فایل راهنما داخل بسته است، اول آن را بخوانید.\n"
    "📥 این خرید همیشه در بخش «خریدهای من» در دسترس است."
)


async def _send_product(bot: Bot, user_id: int, product: Product, invoice_id: int | None = None) -> None:
    caption = f"✅ پرداخت شما تأیید شد.\n📦 {product.name}"
    if product.version:
        caption += f" (نسخه {product.version})"
    caption += _NEXT_STEPS
    if product.license_text:
        caption += f"\n\nلایسنس:\n{product.license_text}"

    # اندازه واقعی فایل روی دیسک ملاک است، نه file_size ثبت‌شده (ممکن است کهنه/اشتباه باشد).
    local_path = Path(product.file_path) if product.file_path else None
    local_size: int | None = None
    if local_path is not None:
        try:
            local_size = local_path.stat().st_size
        except OSError:
            local_size = None
    effective_size = local_size if local_size is not None else (product.file_size or 0)

    if local_size is not None and effective_size <= storage.MAX_TELEGRAM_UPLOAD:
        await bot.send_document(chat_id=user_id, document=FSInputFile(str(local_path)), caption=caption[:1024],
                                reply_markup=_delivery_keyboard(invoice_id))
        return
    if product.r2_key:
        try:
            url = storage.presign_get(product.r2_key)
        except Exception as exc:  # تنظیم نبودن R2 یا خطای boto3: خطای تحویل خوانا برای مالک/خریدار
            raise DeliveryError(f"ساخت لینک دانلود R2 ناموفق بود: {exc}") from exc
        tail = f"\n\n⬇️ لینک دانلود (فقط ۵ دقیقه معتبر است، در صورت انقضا دوباره اطلاع دهید):\n{url}"
        room = TELEGRAM_TEXT_LIMIT - len(tail)
        head = caption if len(caption) <= room else caption[: max(0, room - 1)] + "…"  # حد ۴۰۹۶ تلگرام
        await bot.send_message(chat_id=user_id, text=head + tail, reply_markup=_delivery_keyboard(invoice_id))
        return
    if local_path is not None and local_size is None:
        raise DeliveryError(f"فایل محصول روی دیسک پیدا نشد: {local_path}")
    if effective_size > storage.MAX_TELEGRAM_UPLOAD:
        raise DeliveryError("فایل محصول بزرگ‌تر از سقف تلگرام است و لینک R2 ندارد (R2 پیکربندی یا ثبت نشده)")
    raise DeliveryError("فایل محصول برای تحویل در دسترس نیست")


CLAIM_STALE_SECS = 600  # اگر ارسال بیش از این مدت ادعا شده و تمام نشده، احتمالاً کرش شده است


async def _due_ids() -> list[int]:
    """فاکتورهای PAID که هنوز تحویل نشده و ادعا نشده‌اند (فقط شناسه، بدون قفل)."""
    async with get_session() as s:
        return list((await s.execute(
            select(Invoice.id).where(
                Invoice.status == "PAID",
                Invoice.delivered_at.is_(None),
                Invoice.delivery_claimed_at.is_(None),
                Invoice.delivery_attempts < MAX_DELIVERY_ATTEMPTS,
            ).order_by(Invoice.id)
        )).scalars().all())


async def _claim(inv_id: int, now: int) -> bool:
    """یک فاکتور را درست قبل از ارسالش ادعا و commit می‌کند.

    ادعای هر فاکتور جدا انجام می‌شود، پس یک فاکتور منتظر، ادعای نامشخص ندارد.
    اگر فرآیند وسط ارسال کرش کند، فقط همان یک فاکتور نامشخص می‌ماند.
    """
    async with get_session() as s:
        inv = await s.get(Invoice, inv_id)
        if (inv is None or inv.status != "PAID" or inv.delivered_at is not None
                or inv.delivery_claimed_at is not None
                or (inv.delivery_attempts or 0) >= MAX_DELIVERY_ATTEMPTS):
            return False
        inv.delivery_claimed_at = now
        inv.delivery_attempts = (inv.delivery_attempts or 0) + 1
        return True


async def _quarantine_stale(bot: Bot, now: int) -> int:
    """ادعاهای قدیمی که تمام نشده‌اند: دوباره فرستاده نمی‌شوند (ممکن است فایل قبلاً رسیده باشد).

    خریدار همیشه می‌تواند از «خریدهای من» فایل را بگیرد؛ مالک هم یک‌بار خبردار می‌شود.
    """
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice).where(
                Invoice.status == "PAID",
                Invoice.delivered_at.is_(None),
                Invoice.delivery_claimed_at.is_not(None),
                Invoice.delivery_claimed_at < now - CLAIM_STALE_SECS,
                Invoice.delivery_attempts < MAX_DELIVERY_ATTEMPTS,
            )
        )).scalars().all()
        stuck = []
        for inv in rows:
            inv.delivery_attempts = MAX_DELIVERY_ATTEMPTS  # دیگر خودکار تلاش نمی‌شود
            inv.delivery_error = "نامشخص: ارسال شاید انجام شده؛ بررسی دستی"
            record_event(s, inv.id, "DELIVERY_STUCK", "", now)
            product = await s.get(Product, inv.product_id) if inv.product_id else None
            stuck.append((inv.id, inv.user_id, product))
    for inv_id, user_id, product in stuck:
        await _alert_owner_stuck(bot, inv_id, user_id, product)
    return len(stuck)


async def deliver_paid(bot: Bot, now: int | None = None) -> int:
    """فاکتورهای PAID را تحویل می‌دهد. هر تحویل موفق بلافاصله ثبت می‌شود.

    ترتیب: ادعا (commit) → ارسال → ثبت موفقیت (commit) برای هر فاکتور.
    بنابراین کرش وسط کار حداکثر یک فایل را «نامشخص» می‌گذارد و هیچ فایلی دوبار خودکار فرستاده نمی‌شود.
    تعداد موفق را برمی‌گرداند.
    """
    now = now_ts() if now is None else now
    await _quarantine_stale(bot, now)
    delivered = 0
    for inv_id in await _due_ids():
        if not await _claim(inv_id, now):
            continue
        async with get_session() as s:
            inv = await s.get(Invoice, inv_id)
            product = await s.get(Product, inv.product_id) if inv.product_id else None
            try:
                if product is None:
                    raise DeliveryError("محصول این صورتحساب پیدا نشد")
                await _send_product(bot, inv.user_id, product, invoice_id=inv.id)
            except Exception as exc:  # noqa: BLE001 - خطا ثبت می‌شود و در تیک بعدی دوباره تلاش می‌شود
                inv.delivery_claimed_at = None
                inv.delivery_error = str(exc)[:500]
                log.warning("delivery failed invoice_id=%s user_id=%s attempts=%s error=%s",
                            inv.id, inv.user_id, inv.delivery_attempts, exc)
                record_event(s, inv.id, "DELIVERY_FAILED", str(exc)[:150], now)
                if inv.delivery_attempts == MAX_DELIVERY_ATTEMPTS:
                    # آخرین تلاش شکست خورد: خریدار پول داده و فایل نگرفته. مالک باید خبردار شود.
                    await _alert_owner_undelivered(bot, inv, product, exc)
                continue
            inv.delivered_at = now
            inv.delivery_error = None
            inv.delivery_claimed_at = None
            record_event(s, inv.id, "DELIVERED", "", now)
            s.add(AnalyticsEvent(user_id=inv.user_id, event_name="order_completed",
                                 product_id=inv.product_id, invoice_id=inv.id, detail="", created_at=now))
            delivered += 1
    return delivered


async def _alert_owner_stuck(bot: Bot, inv_id: int, user_id: int, product: Product | None) -> None:
    oid = owner_id()
    if oid is None:
        log.error("invoice %s stuck in delivery and OWNER_TELEGRAM_ID is not set", inv_id)
        return
    name = product.name if product else "محصول حذف‌شده"
    text = (
        "⚠️ ارسال فایل نامشخص ماند\n"
        f"فاکتور #{inv_id} · {name}\n"
        f"آیدی خریدار: {user_id}\n\n"
        "ارسال شروع شده ولی تأیید نشده (احتمالاً ربات وسط کار ری‌استارت شده). "
        "برای جلوگیری از فرستادن دوباره، خودکار تلاش نمی‌شود. "
        "اگر خریدار فایل را نگرفته، او می‌تواند از «📥 خریدهای من» دریافت کند."
    )
    try:
        await bot.send_message(oid, text)
    except Exception:
        log.exception("could not alert owner about stuck invoice %s", inv_id)


async def _alert_owner_undelivered(bot: Bot, inv: Invoice, product: Product | None, exc: Exception) -> None:
    """هشدار یک‌باره به مالک برای فاکتوری که پرداخت شده ولی تحویل نشده است."""
    oid = owner_id()
    if oid is None:
        log.error("invoice %s undelivered and OWNER_TELEGRAM_ID is not set", inv.id)
        return
    name = product.name if product else "محصول حذف‌شده"
    text = (
        "🚨 تحویل خودکار ناموفق ماند\n"
        f"فاکتور #{inv.id} · {name}\n"
        f"آیدی خریدار: {inv.user_id}\n"
        f"خطا: {str(exc)[:300]}\n\n"
        f"پرداخت انجام شده است. بعد از رفع مشکل، فایل را دستی بفرستید "
        f"یا خریدار با «📥 خریدهای من» دوباره دریافت کند."
    )
    try:
        await bot.send_message(oid, text)
    except Exception:
        log.exception("could not alert owner about undelivered invoice %s", inv.id)


async def _alert_owner_reverted(bot: Bot, net_key: str, invoice_ids: list[int]) -> None:
    """مالک را خبر می‌کند که تراکنش‌های این فاکتورها در reorg از زنجیره رفته‌اند."""
    oid = owner_id()
    if oid is None:
        log.error("reverted invoices %s on %s but OWNER_TELEGRAM_ID is not set", invoice_ids, net_key)
        return
    ids = ", ".join(f"#{i}" for i in invoice_ids)
    text = (
        f"♻️ برگشت reorg روی {net_key}\n"
        f"فاکتورهای {ids} برگشتند (تراکنش دیگر در زنجیره نیست).\n"
        "خریدار می‌تواند هش تراکنش را دوباره بفرستد؛ پرداخت دوباره بررسی می‌شود."
    )
    try:
        await bot.send_message(oid, text)
    except Exception:
        log.exception("could not alert owner about reverted invoices %s", ids)


def owner_id() -> int | None:
    raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return int(raw) if raw.isdigit() else None


# آخرین شمارش تأییدی که روی پیام وضعیت نشان داده شد؛ از ویرایش‌های بی‌دلیل و محدودیت نرخ تلگرام جلوگیری می‌کند.
_STATUS_SHOWN: dict[int, int] = {}


async def refresh_status_messages(bot: Bot, nets: dict[str, Network], report: dict) -> None:
    """ویرایش زنده‌ی پیام «در انتظار تأیید» خریدار با شمارش تأییدها (بدون RPC اضافه).

    نوک زنجیره از گزارش همین تیک settle_tick می‌آید. فقط وقتی شمارش عوض شده ویرایش می‌شود
    (تیک ۱۵ ثانیه‌ای یعنی سقف ویرایش ≈ هر ۱۵ ثانیه برای هر فاکتور، و عملاً فقط با تغییر بلاک).
    هر خطا فقط همان پیام را رد می‌کند؛ مسیر تسویه/تحویل هرگز به این ویرایش‌ها وابسته نیست.
    """
    for key, net in nets.items():
        entry = report.get(key)
        tip = entry.get("tip") if isinstance(entry, dict) else None
        if tip is None:
            continue
        async with get_session() as s:
            rows = list((await s.execute(
                select(Invoice).where(
                    Invoice.network == key,
                    Invoice.status.in_(["DETECTED", "UNDERPAID", "PAID"]),
                    Invoice.status_message_id.is_not(None),
                ).order_by(Invoice.id).limit(100)
            )).scalars().all())
            plan = [(inv.id, inv.user_id, inv.status, inv.status_message_id, inv.block_number,
                     inv.tracking_code) for inv in rows]
        clear_ids: list[int] = []
        for inv_id, user_id, status, msg_id, block, tracking in plan:
            if status == "PAID":
                text = "✅ پرداخت شما تأیید شد؛ فایل در پیام بعدی ارسال می‌شود."
                shown_key = None
            elif status == "UNDERPAID":
                if block is None:
                    continue
                conf = max(1, int(tip) - int(block) + 1)
                if conf >= net.confirmations:
                    # تراکنش تثبیت شد؛ از اینجا به بعد حرکت با مالک است، نه با شبکه.
                    if _STATUS_SHOWN.get(inv_id) == net.confirmations:
                        continue
                    text = ("✅ تراکنش شما روی شبکه تثبیت شد و به دلیل کسری جزئی مبلغ، "
                            "برای تأیید نهایی به مدیریت ارسال شده است.\n"
                            "نیازی به پرداخت دوباره نیست؛ نتیجه همین‌جا اعلام می‌شود."
                            + (f"\n🔖 کد پیگیری: {tracking}" if tracking else ""))
                    shown_key = net.confirmations
                else:
                    if _STATUS_SHOWN.get(inv_id) == conf:
                        continue
                    text = (f"⏳ تراکنش ثبت شد؛ {conf} از {net.confirmations} تأیید شبکه رسیده است.\n"
                            "مبلغ دریافتی کسری دارد؛ بعد از تثبیت روی شبکه برای تأیید نهایی به مدیریت ارسال می‌شود."
                            + (f"\n🔖 کد پیگیری: {tracking}" if tracking else ""))
                    shown_key = conf
            else:  # DETECTED
                if block is None:
                    continue
                conf = max(1, int(tip) - int(block) + 1)
                if conf >= net.confirmations:
                    continue  # تیک بعدی PAID می‌شود و متن نهایی می‌گیرد
                if _STATUS_SHOWN.get(inv_id) == conf:
                    continue
                text = (f"⏳ تراکنش ثبت شد؛ {conf} از {net.confirmations} تأیید شبکه رسیده است.\n"
                        "بعد از تأیید نهایی، فایل خودکار ارسال می‌شود."
                        + (f"\n🔖 کد پیگیری: {tracking}" if tracking else ""))
                shown_key = conf
            try:
                await bot.edit_message_text(chat_id=user_id, message_id=msg_id, text=text)
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    if shown_key is not None:
                        _STATUS_SHOWN[inv_id] = shown_key
                    if status == "PAID":
                        clear_ids.append(inv_id)
                    continue
                clear_ids.append(inv_id)  # پیام پاک/قدیمی شده؛ دیگر دنبالش نمی‌رویم
                continue
            except TelegramForbiddenError:
                clear_ids.append(inv_id)  # خریدار بات را بلاک کرده؛ تحویل هم ناممکن است، ولی پیگیری نکن
                continue
            except TelegramAPIError:
                log.debug("status message edit failed invoice=%s", inv_id, exc_info=True)
                continue
            except Exception:  # noqa: BLE001 - ویرایش وضعیت نباید تیک پرداخت را بخواباند
                log.debug("status message edit failed invoice=%s", inv_id, exc_info=True)
                continue
            if shown_key is not None:
                _STATUS_SHOWN[inv_id] = shown_key
            if status == "PAID":
                clear_ids.append(inv_id)
        if clear_ids:
            async with get_session() as s:
                for inv_id in clear_ids:
                    inv = await s.get(Invoice, inv_id)
                    if inv is not None:
                        inv.status_message_id = None
                    _STATUS_SHOWN.pop(inv_id, None)
                await s.commit()


async def _has_analytics_event(event_name: str, invoice_id: int) -> bool:
    async with get_session() as s:
        return (await s.execute(
            select(AnalyticsEvent.id).where(
                AnalyticsEvent.event_name == event_name,
                AnalyticsEvent.invoice_id == invoice_id).limit(1)
        )).first() is not None


def _owner_underpaid_keyboard(invoice_id: int, tx_hash: str | None) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(text="✅ تأیید کسری و ارسال فایل", callback_data=f"upa:a:{invoice_id}"),
        InlineKeyboardButton(text="❌ رد پرداخت", callback_data=f"upa:r:{invoice_id}"),
    ]]
    if tx_hash:
        rows.append([InlineKeyboardButton(
            text="🔍 مشاهده تراکنش در BscScan",
            url=f"https://bscscan.com/tx/{tx_hash}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_owner_underpaid_alert(bot: Bot, oid: int, item: dict, *, reminder: bool) -> bool:
    """ارسال هشدار پرداخت ناقص به مالک؛ True یعنی تحویل داده شد (یا مالک بات را بلاک کرده)."""
    import html as _html

    product = _html.escape(item["product_name"])
    title = "⏰ یادآوری پرداخت ناقص" if reminder else "🚨 پرداخت ناقص شناسایی شد"
    text = (
        f"{title} — سفارش #{item['id']}\n\n"
        f"📦 محصول: {product}\n"
        f"💰 مبلغ فاکتور: <code>{format_micro(item['expected_micro'])} USDT</code>\n"
        f"💸 مبلغ رسیده: <code>{format_micro(item['received_micro'])} USDT</code>\n"
        f"▫️ کسری: <code>{format_micro(item['expected_micro'] - item['received_micro'])} USDT</code>\n"
        f"👤 خریدار: <code>{item['user_id']}</code>\n"
        f"🔖 کد پیگیری: <code>{_html.escape(item['tracking'])}</code>\n\n"
        "آیا با همین مبلغ کسری‌دار، فایل برای خریدار ارسال شود؟"
    )
    try:
        await bot.send_message(chat_id=oid, text=text, parse_mode="HTML",
                               reply_markup=_owner_underpaid_keyboard(item["id"], item["tx_hash"]))
        return True
    except TelegramForbiddenError:
        log.error("owner blocked the bot; underpaid alert for invoice %s cannot be delivered", item["id"])
        return True  # دوباره تلاش کردن بی‌فایده است؛ با رویداد قفل می‌شود
    except TelegramAPIError:
        log.exception("underpaid alert send failed invoice=%s (retry next tick)", item["id"])
        return False


async def handle_underpaid(bot: Bot, nets: dict[str, Network], report: dict,
                           now: int | None = None) -> None:
    """هشدار مالک برای UNDERPAID بعد از تأیید کامل شبکه + یادآوری بعد از مهلت بررسی.

    دکمه‌های مالک فقط وقتی ساخته می‌شوند که تأییدها کامل شده باشد (محافظ reorg).
    اگر مالک دیر جواب بدهد فاکتور خودکار رد نمی‌شود؛ فقط یادآوری می‌رود و خریدار خبر می‌شود.
    """
    now = now_ts() if now is None else int(now)
    oid = owner_id()
    if oid is None:
        return
    for key, net in nets.items():
        entry = report.get(key)
        tip = entry.get("tip") if isinstance(entry, dict) else None
        if tip is None:
            continue
        async with get_session() as s:
            rows = list((await s.execute(
                select(Invoice).where(Invoice.network == key, Invoice.status == "UNDERPAID")
                .order_by(Invoice.id).limit(50)
            )).scalars().all())
            plan = []
            product_ids = {inv.product_id for inv in rows if inv.product_id}
            names = {}
            if product_ids:
                for prod in (await s.execute(
                        select(Product).where(Product.id.in_(product_ids)))).scalars().all():
                    names[prod.id] = prod.name
            for inv in rows:
                plan.append((inv.id, inv.user_id, inv.product_id, inv.expected_micro, inv.token,
                             inv.tx_hash, inv.block_number, inv.tracking_code,
                             inv.status_message_id, inv.underpaid_expires_at))
            received_map: dict[int, int] = {}
            if plan:
                from payments.models import ConsumedTransfer

                decimals = {t.symbol: t.decimals for t in net.tokens}
                token_of = {p[0]: p[4] for p in plan}
                for ct in (await s.execute(
                        select(ConsumedTransfer).where(
                            ConsumedTransfer.invoice_id.in_([p[0] for p in plan])))).scalars().all():
                    dec = decimals.get(token_of.get(ct.invoice_id or -1, ""), 18)
                    micro = raw_to_micro(int(ct.amount_raw), dec)
                    if micro is not None and ct.invoice_id is not None:
                        received_map[ct.invoice_id] = micro
        for (inv_id, user_id, product_id, expected, _token_symbol, tx_hash, block, tracking,
             msg_id, review_deadline) in plan:
            if block is None or inv_id not in received_map:
                continue
            conf = int(tip) - int(block) + 1
            item = {"id": inv_id, "user_id": user_id,
                    "product_name": names.get(product_id or 0, "محصول دیجیتال"),
                    "expected_micro": expected, "received_micro": received_map[inv_id],
                    "tracking": tracking or "—", "tx_hash": tx_hash}
            if conf >= net.confirmations and not await _has_analytics_event("underpaid_alerted", inv_id):
                if await _send_owner_underpaid_alert(bot, oid, item, reminder=False):
                    async with get_session() as s:
                        s.add(AnalyticsEvent(user_id=user_id, event_name="underpaid_alerted",
                                             product_id=product_id, invoice_id=inv_id,
                                             detail=f"conf={conf}", created_at=now))
                        await s.commit()
            if (review_deadline is not None and review_deadline <= now
                    and not await _has_analytics_event("underpaid_reminded", inv_id)):
                if await _send_owner_underpaid_alert(bot, oid, item, reminder=True):
                    async with get_session() as s:
                        s.add(AnalyticsEvent(user_id=user_id, event_name="underpaid_reminded",
                                             product_id=product_id, invoice_id=inv_id,
                                             detail="", created_at=now))
                        await s.commit()
                    if msg_id:
                        try:
                            await bot.edit_message_text(
                                chat_id=user_id, message_id=msg_id,
                                text=("⏳ بررسی پرداخت شما هنوز در صف مدیریت است و انجام می‌شود.\n"
                                      "برای پیگیری سریع‌تر می‌توانید از پشتیبانی پیام دهید."
                                      + (f"\n🔖 کد پیگیری: {tracking}" if tracking else "")),
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                    InlineKeyboardButton(text="🆘 گفتگو با پشتیبانی",
                                                         callback_data=f"iss:{inv_id}")]]))
                        except Exception:  # noqa: BLE001 - پیام خریدار فرعی است؛ هشدار مالک اصل کار است
                            log.debug("buyer reminder edit failed invoice=%s", inv_id, exc_info=True)


async def nudge_expiring(bot: Bot, now: int | None = None) -> None:
    """یادآوری یک‌باره برای فاکتورهای PENDING در ۱۰ دقیقه پایانی مهلت (بدون دکمه تمدید؛ تمدید یعنی ریسک مبلغ)."""
    import html as _html

    now = now_ts() if now is None else int(now)
    async with get_session() as s:
        rows = list((await s.execute(
            select(Invoice).where(
                Invoice.status == "PENDING",
                Invoice.expires_at > now,
                Invoice.expires_at <= now + 600,
            ).order_by(Invoice.expires_at).limit(50)
        )).scalars().all())
        plan = [(inv.id, inv.user_id, inv.expected_micro, inv.token, inv.deposit_address,
                 inv.tracking_code) for inv in rows]
    for inv_id, user_id, expected, token, address, tracking in plan:
        if (await _has_analytics_event("invoice_nudge_sent", inv_id)
                or await _has_analytics_event("invoice_nudge_blocked", inv_id)):
            continue
        text = (
            "⏳ کمتر از ۱۰ دقیقه تا پایان مهلت صورتحساب شما مانده است.\n\n"
            f"💰 مبلغ دقیق: <code>{format_micro(expected)} {_html.escape(token)}</code>\n"
            f"📥 آدرس: <code>{_html.escape(address)}</code>\n"
            f"🔖 کد پیگیری: <code>{_html.escape(tracking or '—')}</code>\n\n"
            "اگر پرداخت را انجام داده‌اید، هش را با دکمه «📤 ارسال هش تراکنش» بفرستید. "
            "اگر هنوز نفرستاده‌اید، آدرس و شبکه BSC را یک بار دیگر دقیق بررسی کنید."
        )
        try:
            await bot.send_message(chat_id=user_id, text=text, parse_mode="HTML")
        except TelegramForbiddenError:
            event_name = "invoice_nudge_blocked"
        except TelegramAPIError:
            log.debug("invoice nudge failed invoice=%s (retry next tick)", inv_id, exc_info=True)
            continue
        except Exception:  # noqa: BLE001
            log.debug("invoice nudge failed invoice=%s (retry next tick)", inv_id, exc_info=True)
            continue
        else:
            event_name = "invoice_nudge_sent"
        async with get_session() as s:
            s.add(AnalyticsEvent(user_id=user_id, event_name=event_name, invoice_id=inv_id,
                                 detail="", created_at=now))
            await s.commit()


async def payment_tick(bot: Bot, nets: dict[str, Network],
                       breaker: RpcCircuitBreaker | None = None) -> dict:
    report: dict = {}
    for key, net in nets.items():
        rpc = RpcClient(net.rpc_urls, breaker=breaker)
        try:
            report[key] = await settle_tick(net, rpc)
            if report[key].get("reverted"):
                await _alert_owner_reverted(bot, key, report[key]["reverted"])
        except Exception as exc:  # noqa: BLE001 - یک شبکه‌ی خراب نباید بقیه‌ی شبکه‌ها را متوقف کند
            log.error("scan failed on %s: %s", key, exc)
            report[key] = {"error": str(exc)}
        finally:
            await rpc.aclose()
    try:
        await refresh_status_messages(bot, nets, report)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - ویرایش پیام وضعیت نباید تحویل را عقب بیندازد
        log.exception("status message refresh failed")
    for _step in (lambda: handle_underpaid(bot, nets, report), lambda: nudge_expiring(bot)):
        try:
            await _step()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - این قدم‌ها فرعی‌اند؛ تیک پرداخت نباید بخوابد
            log.exception("payment tick side-step failed")
    report["delivered"] = await deliver_paid(bot)
    errors = [f"{k}: {v['error']}" for k, v in report.items() if isinstance(v, dict) and "error" in v]
    await record_beat(now_ts(), error="; ".join(errors) or None)
    return report


async def _safe_beat(error: str) -> None:
    try:
        await record_beat(now_ts(), error=error)
    except Exception:
        log.exception("could not record heartbeat")


async def _startup_storage_check(bot: Bot) -> None:
    """یک‌بار بعد از گرفتن قفل تک‌اینستنس: پوشه فایل‌ها سر جایش هست؟ محصول R2-دار بدون R2 نداریم؟

    خطای پیکربندی باید هنگام استارتاپ معلوم شود، نه وسط تحویل اولین مشتری.
    این تابع هیچ‌وقت حلقه را نمی‌خواباند (best-effort).
    """
    try:
        problems: list[str] = []
        product_dir = Path(catalog.DEFAULT_STORAGE_DIR)
        if not product_dir.exists():
            problems.append(
                f"پوشه فایل‌های محصول پیدا نیست: {product_dir} "
                "(Volume روی /data وصل است؟ DIGITAL_STORAGE_DIR درست است؟)")
        if not storage.r2_configured():
            async with get_session() as s:
                big = (await s.execute(select(func.count(Product.id)).where(or_(
                    Product.file_size > storage.MAX_TELEGRAM_UPLOAD,
                    Product.r2_key.is_not(None))))).scalar_one()
            if big:
                problems.append(
                    f"{big} محصول بزرگ/R2-دار در دیتابیس هست ولی R2 پیکربندی نشده؛ تحویل آن‌ها ناموفق می‌ماند.")
        if not problems:
            log.info("storage check OK (dir=%s, r2=%s)", product_dir, storage.r2_configured())
            return
        text = "⚠️ بررسی استارتاپ ذخیره‌سازی:\n" + "\n".join(f"• {p}" for p in problems)
        log.error(text)
        oid = owner_id()
        if oid:
            try:
                await bot.send_message(oid, text)
            except Exception:
                log.exception("could not notify owner about storage problems")
    except Exception:
        log.exception("startup storage check failed")


async def run_payment_loop(bot: Bot, interval: int = 15) -> None:
    nets = load_networks()
    if not nets:
        log.info("هیچ شبکه‌ی پرداختی تنظیم نشده؛ حلقه‌ی پرداخت اجرا نمی‌شود")
        return
    log.info("حلقه‌ی پرداخت برای شبکه‌ها: %s", ", ".join(nets))
    lock = _InstanceLock()
    breaker = RpcCircuitBreaker()   # مشترک بین همه تیک‌ها: آدرس مرده دوباره تایم‌اوت کامل نمی‌سوخت
    held = False
    notified = False
    storage_checked = False
    try:
        while True:
            if not held:
                held = await lock.acquire()
                if not held:
                    if not notified:
                        notified = True
                        log.error("instance lock is held by another process; payment loop idle")
                        oid = owner_id()
                        if oid:
                            try:
                                await bot.send_message(
                                    oid,
                                    "⛔ نمونه‌ی دیگری از بات با همین دیتابیس در حال اجراست؛ "
                                    "این نمونه برای جلوگیری از تسویه/تحویل دوبل متوقف ماند. "
                                    "روی Railway فقط یک replica از worker نگه دار.")
                            except Exception:
                                log.exception("could not notify owner about instance lock")
                    await asyncio.sleep(interval)
                    continue
            if not storage_checked:
                storage_checked = True
                await _startup_storage_check(bot)
            try:
                await payment_tick(bot, nets, breaker=breaker)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("payment tick crashed")
                await _safe_beat(str(exc))
            await asyncio.sleep(interval)
    finally:
        await lock.release()
