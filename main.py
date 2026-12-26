"""نقطه ورود بات تلگرام فروشگاه (aiogram v3).

در اینجا بات و Dispatcher ساخته می‌شوند و هندلرها وصل می‌گردند.
برای اجرا:  python main.py
"""
import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from backup import run_backup_loop
from config import BOT_TOKEN
from database import init_db
from handlers import buy, chat, issues, menu, owner, panel, purchases, sales, support
from payments.worker import run_payment_loop

# لاگ‌گیری برای مشاهده بهتر رویدادها (مفید در اجرای واقعی و دیباگ)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s: %(message)s",
)


# ساخت Dispatcher در سطح ماژول (برای تست‌پذیری و استفاده مجدد)
dp = Dispatcher()

# ترتیب مهم است: منو اول (دکمه‌ها همیشه کار می‌کنند)، بعد مالک و خرید، و گفتگوی AI و
# پاسخ راهنما آخر (هر متنی که جای دیگری گرفته نشد).
dp.include_router(menu.router)
dp.include_router(owner.router)
dp.include_router(panel.router)
dp.include_router(issues.router)
dp.include_router(support.router)
dp.include_router(purchases.router)
dp.include_router(sales.router)
dp.include_router(buy.router)
dp.include_router(chat.router)

BUYER_COMMANDS = [
    BotCommand(command="start", description="شروع و منو"),
    BotCommand(command="shop", description="فهرست محصولات"),
    BotCommand(command="search", description="جستجوی محصول"),
    BotCommand(command="help", description="راهنما"),
    BotCommand(command="purchases", description="خریدهای من"),
]
OWNER_COMMANDS = BUYER_COMMANDS + [
    BotCommand(command="addproduct", description="افزودن محصول"),
    BotCommand(command="products", description="مدیریت محصولات"),
    BotCommand(command="sales", description="گزارش فروش"),
    BotCommand(command="panel", description="پنل مدیریت"),
    BotCommand(command="reply", description="جواب به پشتیبانی"),
    BotCommand(command="backup", description="بک‌آپ الان"),
    BotCommand(command="cancel", description="لغو فرم جاری"),
]


async def setup_commands(bot: Bot, owner_id: int | None) -> None:
    """منوی دستورات: خریدار فقط دستورهای عمومی را می‌بیند؛ دستورهای مالک فقط در چت مالک."""
    await bot.set_my_commands(BUYER_COMMANDS, scope=BotCommandScopeDefault())
    if owner_id:
        await bot.set_my_commands(OWNER_COMMANDS, scope=BotCommandScopeChat(chat_id=owner_id))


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

    await setup_commands(bot, owner_id)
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
