"""پشتیبانی: پیام خریدار به مالک فوروارد می‌شود؛ مالک با /reply جواب می‌دهد."""
import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from handlers.keyboards import (
    BTN_BACK,
    BTN_SUPPORT,
    Support,
    main_menu_keyboard,
    owner_id,
)

router = Router()
log = logging.getLogger("support")


@router.message(F.text == BTN_SUPPORT)
async def start_support(message: Message, state: FSMContext) -> None:
    if owner_id() is None:
        await message.answer("پشتیبانی در حال حاضر در دسترس نیست.")
        return
    await state.set_state(Support.waiting)
    await message.answer(
        "📞 پیام خود را بنویسید (متن، عکس یا فایل). مشکل را کامل شرح دهید تا سریع‌تر جواب بگیرید.\n"
        "برای انصراف «🔙 بازگشت به منو» را بزنید.",
    )


@router.message(Support.waiting, F.text == BTN_BACK)
async def cancel_support(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🏠 منو", reply_markup=main_menu_keyboard(message.from_user.id))


@router.message(Support.waiting)
async def forward_to_owner(message: Message, state: FSMContext) -> None:
    oid = owner_id()
    user = message.from_user
    name = user.full_name or "-"
    username = f"@{user.username}" if user.username else "بدون یوزرنیم"
    await state.clear()
    try:
        await message.bot.send_message(
            oid,
            f"📩 پیام پشتیبانی\nاز: {name} ({username})\nآیدی: {user.id}\n"
            f"برای جواب: /reply {user.id} متن",
        )
        await message.bot.forward_message(chat_id=oid, from_chat_id=message.chat.id, message_id=message.message_id)
    except Exception:
        log.exception("support forward failed")
        await message.answer("⚠️ ارسال پیام انجام نشد. دوباره تلاش کنید.", reply_markup=main_menu_keyboard(user.id))
        return
    await message.answer("✅ پیام شما برای پشتیبانی ارسال شد. به‌زودی جواب می‌گیرید.",
                         reply_markup=main_menu_keyboard(user.id))


@router.message(Command("reply"))
async def cmd_reply(message: Message, command: CommandObject, bot: Bot) -> None:
    if message.from_user.id != owner_id():
        return  # برای غیرمالک بی‌صدا رد می‌شود
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[0].isdigit():
        await message.answer("فرمت: /reply <آیدی خریدار> <متن جواب>")
        return
    try:
        await bot.send_message(int(parts[0]), f"📞 پاسخ پشتیبانی:\n\n{parts[1]}")
        await message.answer("✅ ارسال شد.")
    except Exception as exc:  # noqa: BLE001 - خطای ارسال به خریدار به مالک نشان داده می‌شود
        await message.answer(f"⚠️ ارسال نشد: {exc}")
