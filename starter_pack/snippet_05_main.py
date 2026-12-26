"""نقطه‌ی ورود — راه‌اندازی و اجراِ بات فروشگاه.

اجرا:  python main.py
"""
import asyncio
import logging

from aiogram import Bot, Dispatcher

from snippet_01_config import BOT_TOKEN
from snippet_02_database import init_db
from snippet_06_buyer_ui import router as buyer_router
from snippet_06_buyer_ui import main_menu_keyboard, _carts, _states

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s: %(message)s",
)

dp = Dispatcher()

# UI دکمه‌ای برای خریدار به Dispatcher وصل می‌شود
dp.include_router(buyer_router)


# ===== دستور /start =====
@dp.message()
async def cmd_start(message):
    if message.text and message.text.startswith("/start"):
        uid = message.from_user.id
        _carts.pop(uid, None)
        _states.pop(uid, None)
        await message.answer(
            "👋 بات فروشگاه سلام می‌گوید.\n"
            "برای خرید از دکمه‌های زیر استفاده کن:",
            reply_markup=main_menu_keyboard(),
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
