"""نقطه ورود بات تلگرام فروشگاه (aiogram v3).

در اینجا بات و Dispatcher ساخته می‌شوند و هندلرها وصل می‌گردند.
برای اجرا:  python main.py
"""
import asyncio
import logging
import os

from aiogram import Bot, Dispatcher

from config import BOT_TOKEN
from database import init_db
from backup import run_backup_loop
from handlers import buy, chat, common, owner, shop
from payments.worker import run_payment_loop

# لاگ‌گیری برای مشاهده بهتر رویدادها (مفید در اجرای واقعی و دیباگ)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s: %(message)s",
)


# ساخت Dispatcher در سطح ماژول (برای تست‌پذیری و استفاده مجدد)
dp = Dispatcher()

# اتصال هندلرها (ترتیب مهم است: common (دستورات) و shop (فروشگاه) قبل از chat)
dp.include_router(common.router)
dp.include_router(owner.router)
dp.include_router(buy.router)
dp.include_router(shop.router)
dp.include_router(chat.router)


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN تنظیم نشده است. یک فایل .env بساز و طبق .env.example پرش کن."
        )

    # ساخت جدول‌های دیتابیس اگر هنوز وجود نداشته‌اند
    await init_db()

    bot = Bot(token=BOT_TOKEN)

    owner_raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    owner_id = int(owner_raw) if owner_raw.isdigit() else None

    payment_task = asyncio.create_task(run_payment_loop(bot))
    backup_task = asyncio.create_task(run_backup_loop(bot, owner_id))
    print("✅ Bot started. Press Ctrl+C to stop.")
    try:
        await dp.start_polling(bot)
    finally:
        payment_task.cancel()
        backup_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
