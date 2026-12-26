"""گزارش فروش برای مالک: تعداد، جمع مبلغ، معلق‌ها و تحویل‌نشده‌ها."""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy import func, select

from database import Product, get_session
from handlers.keyboards import BTN_SALES
from handlers.owner import is_owner
from payments.models import Invoice
from payments.usdt import format_micro

router = Router()


@router.message(Command("sales"))
@router.message(F.text == BTN_SALES)
async def sales_report(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_owner(message.from_user.id):
        await message.answer("این بخش فقط برای مالک فروشگاه است.")
        return
    async with get_session() as s:
        paid = (await s.execute(select(func.count(Invoice.id), func.coalesce(func.sum(Invoice.expected_micro), 0))
                                .where(Invoice.status == "PAID"))).one()
        pending = (await s.execute(select(func.count(Invoice.id))
                                   .where(Invoice.status.in_(["PENDING", "DETECTED"])))).scalar_one()
        undelivered = (await s.execute(select(func.count(Invoice.id)).where(
            Invoice.status == "PAID", Invoice.delivered_at.is_(None)))).scalar_one()
        recent = (await s.execute(
            select(Invoice, Product).outerjoin(Product, Product.id == Invoice.product_id)
            .where(Invoice.status == "PAID").order_by(Invoice.id.desc()).limit(10)
        )).all()

    lines = [
        "📊 گزارش فروش",
        f"فروش موفق: {paid[0]} سفارش",
        f"جمع درآمد: {format_micro(int(paid[1]))} USDT",
        f"در انتظار پرداخت: {pending}",
        f"پرداخت‌شده ولی تحویل‌نشده: {undelivered}" + ("  ⚠️" if undelivered else ""),
        "",
        "آخرین فروش‌ها:",
    ]
    for inv, product in recent:
        name = product.name if product else "حذف‌شده"
        lines.append(f"• #{inv.id} {name} — {format_micro(inv.expected_micro)} USDT")
    await message.answer("\n".join(lines)[:4000])
