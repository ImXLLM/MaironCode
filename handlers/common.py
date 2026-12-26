"""هندلرهای عمومی: /start و /help."""
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

router = Router()


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(
        "سلام! من بات چت هوشمندم 🤖\n"
        "هر چی دوست داری بپرس یا بنویس تا جواب بدم.\n\n"
        "دستورات:\n"
        "• /start - شروع و خوش‌آمدگویی\n"
        "• /help  - راهنما\n"
        "• /clear - پاک کردن تاریخچه مکالمه"
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "چطور کار می‌کنم:\n"
        "• کافیه پیامت رو بفرستی تا با مدل هوش مصنوعی جواب بدم.\n"
        "• منوی چت تاریخچه رو نگه می‌دارم تا مکالمه پیوسته باشه.\n"
        "• با /clear می‌تونی حافظه مکالمه رو صفر کنی."
    )
