"""حلقه‌ی پس‌زمینه‌ی پرداخت: اسکن شبکه‌ها، انقضا، و تحویل فایل بعد از PAID."""
from __future__ import annotations

import asyncio
import logging
import os
import time

from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import select

from database import Product, get_session
from payments import storage
from payments.models import Invoice
from payments.networks import Network, load_networks
from payments.rpc import RpcClient
from payments.service import settle_tick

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


async def deliver_paid(bot: Bot, now: int | None = None) -> int:
    """فاکتورهای PAID که هنوز تحویل داده نشده‌اند را تحویل می‌دهد. تعداد موفق را برمی‌گرداند."""
    now = int(time.time()) if now is None else now
    delivered = 0
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice).where(
                Invoice.status == "PAID",
                Invoice.delivered_at.is_(None),
                Invoice.delivery_attempts < MAX_DELIVERY_ATTEMPTS,
            )
        )).scalars().all()
        for inv in rows:
            product = await s.get(Product, inv.product_id) if inv.product_id else None
            inv.delivery_attempts = (inv.delivery_attempts or 0) + 1
            try:
                if product is None:
                    raise DeliveryError("محصول این صورتحساب پیدا نشد")
                await _send_product(bot, inv.user_id, product)
                inv.delivered_at = now
                inv.delivery_error = None
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - خطا ثبت می‌شود و در تیک بعدی دوباره تلاش می‌شود
                inv.delivery_error = str(exc)[:500]
                log.warning("delivery failed for invoice %s: %s", inv.id, exc)
                if inv.delivery_attempts == MAX_DELIVERY_ATTEMPTS:
                    # آخرین تلاش شکست خورد: خریدار پول داده و فایل نگرفته. مالک باید خبردار شود.
                    await _alert_owner_undelivered(bot, inv, product, exc)
    return delivered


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
    return report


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
        except Exception:
            log.exception("payment tick crashed")
        await asyncio.sleep(interval)
