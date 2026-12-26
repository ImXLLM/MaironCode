"""نقطه ورود بات تلگرام (aiogram v3).

در اینجا بات و Dispatcher ساخته می‌شوند و هندلرها وصل می‌گردند.
برای اجرا:  python main.py
"""
import asyncio

from aiogram import Bot, Dispatcher

from config import BOT_TOKEN
from handlers import chat, common

# پرامپت سیستمی پیش‌فرض برای مدل (در handlers/chat.py هم قابل تغییر است)
SYSTEM_PROMPT = (
    "You are a helpful, friendly, and concise assistant. "
    "Always reply in the same language the user writes in."
)


# ساخت Dispatcher در سطح ماژول (برای تست‌پذیری و استفاده مجدد)
dp = Dispatcher()

# اتصال هندلرها (ترتیب مهم است: common قبل از chat)
dp.include_router(common.router)
dp.include_router(chat.router)


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN تنظیم نشده است. یک فایل .env بساز و طبق .env.example پرش کن."
        )

    bot = Bot(token=BOT_TOKEN)

    print("✅ Bot started. Press Ctrl+C to stop.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
