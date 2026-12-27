"""نقطه ورود بات تلگرام فروشگاه (aiogram v3).

در اینجا بات و Dispatcher ساخته می‌شوند و هندلرها وصل می‌گردند.
برای اجرا:  python main.py
"""
import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, ErrorEvent

from backup import run_backup_loop
from broadcasting import run_broadcast_loop
from config import BOT_TOKEN
from database import init_db
from fsm_storage import DatabaseStorage
from handlers import buy, chat, issues, menu, owner, panel, purchases, sales, support
from monitoring import run_monitor_loop
from payments.worker import run_payment_loop
from retention import run_followup_loop, run_retention_loop
from ratelimit import throttle_middleware_from_env

# لاگ‌گیری برای مشاهده بهتر رویدادها (مفید در اجرای واقعی و دیباگ)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s: %(message)s",
)


# ساخت Dispatcher در سطح ماژول (برای تست‌پذیری و استفاده مجدد)
# FSM ماندگار روی دیتابیس (فاز ۶): ری‌استارت بات مکالمه‌ها را پاک نمی‌کند.
dp = Dispatcher(storage=DatabaseStorage())

# تراتل خروجی/ورودی تلگرام؛ پیش‌فرض خاموش و با env روشن می‌شود (ratelimit.py).
dp.update.outer_middleware(throttle_middleware_from_env())


async def _global_error_handler(event: ErrorEvent) -> bool:
    """خطای یک هندلر نباید کل بات را بخواباند؛ لاگ ساخت‌یافته + پیام مودبانه به کاربر."""
    update = event.update
    inner = getattr(update, "event", update)
    user = getattr(inner, "from_user", None)
    chat_obj = getattr(inner, "chat", None) or getattr(getattr(inner, "message", None), "chat", None)
    exc = event.exception
    logging.getLogger("bot.errors").error(
        "unhandled error update_id=%s user_id=%s chat_id=%s",
        getattr(update, "update_id", None),
        getattr(user, "id", None),
        getattr(chat_obj, "id", None),
        exc_info=(type(exc), exc, exc.__traceback__) if exc is not None else None,
    )
    try:
        if getattr(update, "message", None) is not None:
            await update.message.answer("⚠️ خطایی رخ داد. لطفاً دوباره تلاش کنید.")
        elif getattr(update, "callback_query", None) is not None:
            await update.callback_query.answer("⚠️ خطایی رخ داد. دوباره تلاش کنید.", show_alert=True)
    except Exception:  # noqa: BLE001 - اعلان خطا نباید خودش هندلر خطا را بکشد
        pass
    return True


dp.errors.register(_global_error_handler)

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
    BotCommand(command="status", description="وضعیت فروشگاه"),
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
    monitor_task = asyncio.create_task(run_monitor_loop(bot, owner_id))
    retention_task = asyncio.create_task(run_retention_loop())
    followup_task = asyncio.create_task(run_followup_loop(bot))
    weekly_task = asyncio.create_task(panel.run_weekly_report_loop(bot))
    broadcast_task = asyncio.create_task(run_broadcast_loop(bot))
    print("✅ Bot started. Press Ctrl+C to stop.")
    try:
        await dp.start_polling(bot)
    finally:
        payment_task.cancel()
        backup_task.cancel()
        monitor_task.cancel()
        retention_task.cancel()
        followup_task.cancel()
        weekly_task.cancel()
        broadcast_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
