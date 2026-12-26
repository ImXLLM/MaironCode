"""هندلرهای عمومی: /start و /help."""
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from handlers.shop import clear_cart, main_menu_keyboard

router = Router()


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    clear_cart(message.from_user.id)
    await message.answer(
        "👋 بات فروشگاه سلام می‌گوید.\n"
        "برای خرید از دکمه‌های زیر استفاده کن:",
        reply_markup=main_menu_keyboard(),
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "چطور کار می‌کنم:\n"
        "• دکمه‌های منو را بزن تا محصول پیدا کنی، به سبد اضافه کنی و سفارش بدنی.\n"
        "• 🔍جستجو: با متن محصول را پیدا کن\n"
        "• 📋محصولات: لیست همه محصولات\n"
        "• 🛒سبد خرید: ثبت سفارش\n"
        "• 📦سفارشات من: وضعیت سفارش‌ها\n"
        "• برای خرید، شناسه‌ی محصول را بنویس (مثلاً: 1)"
    )
