"""خریدهای من: فهرست خریدهای تأییدشده و دریافت دوباره‌ی فایل (فقط برای همان خریدار)."""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select

from database import Product, get_session
from handlers.keyboards import BTN_PURCHASES
from payments.models import Invoice
from payments.usdt import format_micro
from payments.worker import _send_product

router = Router()
MAX_LIST = 10
# سقف دریافت مجدد برای هر فاکتور در هر اجرای بات (جلوگیری از اسپم آپلود)
MAX_REDELIVERIES = 5
_redeliveries: dict[int, int] = {}


@router.message(Command("purchases"))
@router.message(F.text == BTN_PURCHASES)
async def show_purchases(message: Message, state: FSMContext) -> None:
    await state.clear()
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice, Product)
            .outerjoin(Product, Product.id == Invoice.product_id)
            .where(Invoice.user_id == message.from_user.id, Invoice.status == "PAID")
            .order_by(Invoice.id.desc()).limit(MAX_LIST)
        )).all()
    if not rows:
        await message.answer("هنوز خریدی ثبت نشده. از «🛍 فروشگاه» شروع کنید.")
        return
    for inv, product in rows:
        name = product.name if product else "محصول حذف‌شده"
        text = f"📦 {name}\nمبلغ: {format_micro(inv.expected_micro)} USDT\nفاکتور #{inv.id}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📥 دریافت دوباره", callback_data=f"redl:{inv.id}")
        ]])
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("redl:"))
async def redeliver(cb: CallbackQuery) -> None:
    try:
        inv_id = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    used = _redeliveries.get(inv_id, 0)
    if used >= MAX_REDELIVERIES:
        await cb.answer("سقف دریافت مجدد این خرید پر شده. با پشتیبانی تماس بگیرید.", show_alert=True)
        return
    async with get_session() as s:
        inv = await s.get(Invoice, inv_id)
        if inv is None or inv.user_id != cb.from_user.id or inv.status != "PAID":
            await cb.answer("این خرید پیدا نشد.", show_alert=True)
            return
        product = await s.get(Product, inv.product_id) if inv.product_id else None
    if product is None:
        await cb.answer("این محصول دیگر موجود نیست.", show_alert=True)
        return
    _redeliveries[inv_id] = used + 1
    await cb.answer("در حال ارسال…")
    try:
        await _send_product(cb.bot, cb.from_user.id, product)
    except Exception as exc:  # noqa: BLE001 - خطای تحویل به خریدار نشان داده می‌شود
        await cb.message.answer(f"⚠️ ارسال فایل ناموفق بود: {exc}\nچند دقیقه دیگر دوباره امتحان کنید یا از پشتیبانی کمک بگیرید.")
