"""منوی اصلی: /start، /help، دکمه‌های خریدار، و دکمه‌های مالک.

این روتر اول از همه ثبت می‌شود، پس دکمه‌های منو همیشه کار می‌کنند و هر حالت باز
(مثلاً انتظار هش یا گفتگوی AI) را می‌بندند.
"""
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from database import record_analytics_event
from handlers.buy import search_digital, send_digital_catalog
from handlers.keyboards import (
    BTN_ADD,
    BTN_AI,
    BTN_BACK,
    BTN_BACKUP,
    BTN_HELP,
    BTN_PRODUCTS,
    BTN_SEARCH,
    BTN_SHOP,
    HELP_TEXT,
    AiChat,
    ai_keyboard,
    main_menu_keyboard,
)
from handlers.owner import cmd_addproduct, cmd_backup, cmd_products, is_owner

router = Router()


class SearchState(StatesGroup):
    waiting = State()


WELCOME = (
    "👋 به فروشگاه دیجیتال مایورون خوش آمدید.\n"
    "🛍 محصولات دیجیتال با تحویل خودکار بعد از پرداخت USDT روی شبکه BSC.\n"
    "برای شروع خرید، «🛍 فروشگاه» را بزنید؛ سؤال درباره هر محصول را هم می‌توانید همان‌جا از AI بپرسید."
)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await record_analytics_event(message.from_user.id, "start")
    await message.answer(WELCOME, reply_markup=main_menu_keyboard(message.from_user.id))


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🏠 منو", reply_markup=main_menu_keyboard(message.from_user.id))


@router.message(Command("help"))
@router.message(F.text == BTN_HELP)
async def show_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(HELP_TEXT, reply_markup=main_menu_keyboard(message.from_user.id))


@router.message(F.text == BTN_SHOP)
async def show_shop(message: Message, state: FSMContext) -> None:
    await state.clear()
    await send_digital_catalog(message)


@router.message(F.text == BTN_SEARCH)
async def ask_search(message: Message, state: FSMContext) -> None:
    await state.set_state(SearchState.waiting)
    await message.answer("🔍 نام، توضیح یا برچسب محصول را بنویسید:")


@router.message(SearchState.waiting, F.text)
async def run_search(message: Message, state: FSMContext) -> None:
    await state.clear()
    await search_digital(message, message.text)


@router.message(F.text == BTN_AI)
async def start_ai(message: Message, state: FSMContext) -> None:
    await state.set_state(AiChat.active)
    try:
        await state.update_data(ai_product_id=None)  # ورود از منوی اصلی = بدون کانتکست محصول خاص
    except Exception:  # noqa: BLE001 - در تست‌های موک ممکن است update_data نباشد
        pass
    await record_analytics_event(message.from_user.id, "ai_opened")
    await message.answer(
        "💬 گفتگو با هوش مصنوعی فعال شد. سؤالتان را بنویسید.\n"
        "برای خروج «🔙 بازگشت به منو» را بزنید.",
        reply_markup=ai_keyboard(),
    )


@router.message(F.text == BTN_BACK)
async def back_to_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🏠 منو", reply_markup=main_menu_keyboard(message.from_user.id))


# ----- دکمه‌های مالک: برای غیرمالک هیچ‌کدام دیده نمی‌شود و اگر بزنند، رد می‌شود -----

async def _owner_only(message: Message) -> bool:
    if is_owner(message.from_user.id):
        return True
    await message.answer("این بخش فقط برای مالک فروشگاه است.", reply_markup=main_menu_keyboard(message.from_user.id))
    return False


@router.message(F.text == BTN_ADD)
async def owner_add(message: Message, state: FSMContext) -> None:
    if await _owner_only(message):
        await cmd_addproduct(message, state)


@router.message(F.text == BTN_PRODUCTS)
async def owner_products(message: Message, state: FSMContext) -> None:
    if await _owner_only(message):
        await state.clear()
        await cmd_products(message)


@router.message(F.text == BTN_BACKUP)
async def owner_backup(message: Message, state: FSMContext) -> None:
    if await _owner_only(message):
        await state.clear()
        await cmd_backup(message)
