"""نقطه‌ی ورود — راه‌اندازی و اجراِ بات فروشگاه.

اجرا:  python main.py
"""
import asyncio
import logging

from aiogram import Bot, Dispatcher

from snippet_01_config import BOT_TOKEN
from snippet_02_database import init_db
from snippet_04_tool_calling_handler import router as chat_router
from snippet_04_tool_calling_handler import _history

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s: %(message)s",
)

dp = Dispatcher()

# ابزارهای فروشگاه به Dispatcher وصل می‌شوند
dp.include_router(chat_router)


# ===== دستورات پایه =====
@dp.message()
async def cmd_start(message):
    if message.text and message.text.startswith("/start"):
        _history.pop(message.from_user.id, None)
        await message.answer(
            "👋 بات فروشگاه سلام می‌گوید. می‌توانی محصولات را جستجو کنی، "
            "اطلاعات محصول را ببینی یا سفارش بدهی.\n\n"
            "مثال: محصولات رو نمایش بده  /  محصول ۱ رو بخر"
        )


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN تنظیم نشده است. فایل .env را بررسی کن.")

    # ساخت جدول‌های دیتابیس
    await init_db()

    bot = Bot(token=BOT_TOKEN)
    print("✅ بات فروشگاه راه‌اندازی شد. با Ctrl+C متوقف کن.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
