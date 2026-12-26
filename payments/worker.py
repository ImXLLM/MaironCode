"""حلقه‌ی پس‌زمینه‌ی پرداخت: اسکن شبکه‌ها، انقضا، و تحویل فایل بعد از PAID."""
from __future__ import annotations

import asyncio
import logging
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
from payments.usdt import format_micro

log = logging.getLogger("payments")

MAX_DELIVERY_ATTEMPTS = 5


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
        await bot.send_message(
            chat_id=user_id,
            text=f"{caption}\n\n⬇️ لینک دانلود (فقط ۵ دقیقه معتبر است، در صورت انقضا دوباره اطلاع دهید):\n{url}",
        )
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
            except Exception as exc:  # خطا ثبت می‌شود و در تیک بعدی دوباره تلاش می‌شود
                inv.delivery_error = str(exc)[:500]
                log.warning("delivery failed for invoice %s: %s", inv.id, exc)
    return delivered


async def payment_tick(bot: Bot, nets: dict[str, Network]) -> dict:
    report: dict = {}
    for key, net in nets.items():
        rpc = RpcClient(net.rpc_url)
        try:
            report[key] = await settle_tick(net, rpc)
        except Exception as exc:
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
