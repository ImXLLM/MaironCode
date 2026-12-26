"""حلقه‌ی پس‌زمینه‌ی پرداخت: اسکن شبکه‌ها، انقضا، و تحویل فایل بعد از PAID."""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import select

from database import Product, get_session
from payments import storage
from payments.health import record_beat
from payments.models import Invoice
from payments.networks import Network, load_networks
from payments.rpc import RpcClient
from payments.service import settle_tick
from payments.timeline import record_event
from timeutil import now_ts

log = logging.getLogger("payments")

MAX_DELIVERY_ATTEMPTS = 5


TELEGRAM_TEXT_LIMIT = 4096


class DeliveryError(RuntimeError):
    pass


async def _send_product(bot: Bot, user_id: int, product: Product) -> None:
    caption = f"✅ پرداخت شما تأیید شد.\n📦 {product.name}"
    if product.version:
        caption += f" (نسخه {product.version})"
    if product.license_text:
        caption += f"\n\nلایسنس:\n{product.license_text}"

    size = product.file_size or 0
    if size <= storage.MAX_TELEGRAM_UPLOAD and product.file_path:
        await bot.send_document(chat_id=user_id, document=FSInputFile(product.file_path), caption=caption[:1024])
        return
    if product.r2_key:
        url = storage.presign_get(product.r2_key)
        tail = f"\n\n⬇️ لینک دانلود (فقط ۵ دقیقه معتبر است، در صورت انقضا دوباره اطلاع دهید):\n{url}"
        room = TELEGRAM_TEXT_LIMIT - len(tail)
        head = caption if len(caption) <= room else caption[: max(0, room - 1)] + "…"  # حد ۴۰۹۶ تلگرام
        await bot.send_message(chat_id=user_id, text=head + tail)
        return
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
                await _send_product(bot, inv.user_id, product)
            except Exception as exc:  # noqa: BLE001 - خطا ثبت می‌شود و در تیک بعدی دوباره تلاش می‌شود
                inv.delivery_claimed_at = None
                inv.delivery_error = str(exc)[:500]
                log.warning("delivery failed for invoice %s: %s", inv.id, exc)
                record_event(s, inv.id, "DELIVERY_FAILED", str(exc)[:150], now)
                if inv.delivery_attempts == MAX_DELIVERY_ATTEMPTS:
                    # آخرین تلاش شکست خورد: خریدار پول داده و فایل نگرفته. مالک باید خبردار شود.
                    await _alert_owner_undelivered(bot, inv, product, exc)
                continue
            inv.delivered_at = now
            inv.delivery_error = None
            inv.delivery_claimed_at = None
            record_event(s, inv.id, "DELIVERED", "", now)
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


async def payment_tick(bot: Bot, nets: dict[str, Network]) -> dict:
    report: dict = {}
    for key, net in nets.items():
        rpc = RpcClient(net.rpc_urls)
        try:
            report[key] = await settle_tick(net, rpc)
            if report[key].get("reverted"):
                await _alert_owner_reverted(bot, key, report[key]["reverted"])
        except Exception as exc:  # noqa: BLE001 - یک شبکه‌ی خراب نباید بقیه‌ی شبکه‌ها را متوقف کند
            log.error("scan failed on %s: %s", key, exc)
            report[key] = {"error": str(exc)}
        finally:
            await rpc.aclose()
    report["delivered"] = await deliver_paid(bot)
    errors = [f"{k}: {v['error']}" for k, v in report.items() if isinstance(v, dict) and "error" in v]
    await record_beat(now_ts(), error="; ".join(errors) or None)
    return report


async def _safe_beat(error: str) -> None:
    try:
        await record_beat(now_ts(), error=error)
    except Exception:
        log.exception("could not record heartbeat")


async def run_payment_loop(bot: Bot, interval: int = 15) -> None:
    nets = load_networks()
    if not nets:
        log.info("هیچ شبکه‌ی پرداختی تنظیم نشده؛ حلقه‌ی پرداخت اجرا نمی‌شود")
        return
    log.info("حلقه‌ی پرداخت برای شبکه‌ها: %s", ", ".join(nets))
    while True:
        try:
            await payment_tick(bot, nets)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("payment tick crashed")
            await _safe_beat(str(exc))
        await asyncio.sleep(interval)
