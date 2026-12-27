"""خریدهای من: فهرست خریدهای تأییدشده و دریافت دوباره‌ی فایل (فقط برای همان خریدار)."""
from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select

from database import AnalyticsEvent, Product, ProductReview, get_session
from handlers.keyboards import BTN_PURCHASES, owner_id
from payments.models import Invoice
from payments.usdt import format_micro
from payments.worker import _send_product
from timeutil import now_ts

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
        await _send_product(cb.bot, cb.from_user.id, product, invoice_id=inv_id)
    except Exception as exc:  # noqa: BLE001 - خطای تحویل به خریدار نشان داده می‌شود
        await cb.message.answer(f"⚠️ ارسال فایل ناموفق بود: {exc}\nچند دقیقه دیگر دوباره امتحان کنید یا از پشتیبانی کمک بگیرید.")


@router.callback_query(F.data.startswith("fb:"))
async def on_feedback(cb: CallbackQuery) -> None:
    """بازخورد یک‌کلیکی بعد از تحویل؛ برای هر خرید فقط یک رأی، فقط از صاحب خرید."""
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("up", "down") or not parts[2].isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    sentiment, inv_id = parts[1], int(parts[2])
    event_name = "feedback_up" if sentiment == "up" else "feedback_down"
    async with get_session() as s:
        inv = await s.get(Invoice, inv_id)
        if inv is None or inv.user_id != cb.from_user.id or inv.status != "PAID":
            await cb.answer("این خرید پیدا نشد.", show_alert=True)
            return
        existing = (await s.execute(
            select(AnalyticsEvent.id).where(
                AnalyticsEvent.user_id == cb.from_user.id,
                AnalyticsEvent.invoice_id == inv_id,
                AnalyticsEvent.event_name.in_(["feedback_up", "feedback_down"]),
            ).limit(1)
        )).first()
        if existing is not None:
            await cb.answer("بازخورد شما قبلاً ثبت شده است.", show_alert=True)
            return
        s.add(AnalyticsEvent(user_id=cb.from_user.id, event_name=event_name,
                             product_id=inv.product_id, invoice_id=inv_id,
                             detail=sentiment, created_at=now_ts()))
    if sentiment == "up":
        await cb.answer("ممنون از بازخوردتان ⭐", show_alert=True)
    else:
        await cb.answer("بازخورد شما ثبت شد.", show_alert=True)
        await cb.message.answer(
            "متأسفیم که تجربه خوبی نداشتید. برای رفع مشکل، از دکمه «📞 پشتیبانی» در منوی اصلی پیام دهید؛ "
            "فایل خریداری‌شده هم همیشه در «📥 خریدهای من» در دسترس است."
        )


class Testimonial(StatesGroup):
    """خریدار در حال نوشتن نظر کوتاه درباره خریدش است (از پیگیری ۷۲ ساعته)."""

    waiting = State()


GUIDE_STATIC = (
    "❓ باز کردن و شروع استفاده:\n"
    "۱) فایل با پسوند .zip را دانلود و روی گوشی در بخش «دانلودها» پیدا کنید.\n"
    "۲) ویندوز: روی فایل راست‌کلیک ← Extract All. اندروید: فایل‌منیجر ← گزینه «استخراج» (Extract). "
    "آیفون: در Files روی فایل بزنید و نگه دارید ← Unzip.\n"
    "۳) اگر فایل راهنما (README) داخل بسته هست، اول آن را باز کنید؛ قدم‌های نصب همان‌جا نوشته شده.\n"
    "هنوز به مشکل خوردید؟ از «📞 پشتیبانی» در منوی اصلی پیام دهید."
)


async def _owned_paid_invoice(user_id: int, inv_id: int) -> tuple[Invoice, Product | None] | None:
    async with get_session() as s:
        inv = await s.get(Invoice, inv_id)
        if inv is None or inv.user_id != user_id or inv.status != "PAID":
            return None
        product = await s.get(Product, inv.product_id) if inv.product_id else None
    return inv, product


@router.callback_query(F.data.startswith("guide:"))
async def on_guide(cb: CallbackQuery) -> None:
    """راهنمای اولین استفاده: متن ثابت + README واقعی همان محصول اگر داخل ZIP بوده باشد."""
    raw = (cb.data or "").split(":", 1)[1] if ":" in (cb.data or "") else ""
    if not raw.isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    found = await _owned_paid_invoice(cb.from_user.id, int(raw))
    if found is None:
        await cb.answer("این خرید پیدا نشد.", show_alert=True)
        return
    inv, product = found
    await cb.answer()
    async with get_session() as s:
        s.add(AnalyticsEvent(user_id=cb.from_user.id, event_name="guide_opened",
                             product_id=inv.product_id, invoice_id=inv.id, detail="", created_at=now_ts()))
        await s.commit()
    text = GUIDE_STATIC
    readme = (product.readme_content or "").strip() if product else ""
    if readme:
        text += f"\n\n📖 راهنمای داخل خودِ فایل:\n{readme[:2500]}"
    await cb.message.answer(text[:4000])


@router.callback_query(F.data.startswith("tm:"))
async def on_testimonial_start(cb: CallbackQuery, state: FSMContext) -> None:
    raw = (cb.data or "").split(":", 1)[1] if ":" in (cb.data or "") else ""
    if not raw.isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    inv_id = int(raw)
    found = await _owned_paid_invoice(cb.from_user.id, inv_id)
    if found is None:
        await cb.answer("این خرید پیدا نشد.", show_alert=True)
        return
    await cb.answer()
    await state.set_state(Testimonial.waiting)
    await state.update_data(testimonial_invoice_id=inv_id)
    await cb.message.answer("✍️ نظر کوتاه‌تان را بنویسید (چند جمله کافی است). برای لغو /cancel.")


@router.message(StateFilter(Testimonial.waiting), F.text)
async def on_testimonial_text(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    inv_id = data.get("testimonial_invoice_id")
    if not isinstance(inv_id, int):
        await state.clear()
        return
    found = await _owned_paid_invoice(message.from_user.id, inv_id)
    await state.clear()
    if found is None:
        await message.answer("این خرید پیدا نشد.")
        return
    inv, _product = found
    text = " ".join((message.text or "").split())[:200]
    if not text:
        return
    async with get_session() as s:
        s.add(AnalyticsEvent(user_id=message.from_user.id, event_name="testimonial",
                             product_id=inv.product_id, invoice_id=inv_id,
                             detail=text, created_at=now_ts()))
        await s.commit()
    await message.answer(
        "ممنون از نظرتان 🌿\nآیا اجازه می‌دهید این نظر به‌صورت ناشناس در معرفی محصول نمایش داده شود؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ بله، اجازه می‌دهم", callback_data=f"tmok:{inv_id}"),
            InlineKeyboardButton(text="❌ نه، فقط برای فروشگاه", callback_data=f"tmno:{inv_id}"),
        ]]),
    )


@router.callback_query(F.data.startswith("tmok:") | F.data.startswith("tmno:"))
async def on_testimonial_consent(cb: CallbackQuery) -> None:
    parts = (cb.data or "").split(":", 1)
    if len(parts) != 2 or not parts[1].isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    inv_id = int(parts[1])
    found = await _owned_paid_invoice(cb.from_user.id, inv_id)
    if found is None:
        await cb.answer("این خرید پیدا نشد.", show_alert=True)
        return
    inv, product = found
    review_id: int | None = None
    review_comment = ""
    async with get_session() as s:
        s.add(AnalyticsEvent(user_id=cb.from_user.id, event_name="testimonial_consent",
                             product_id=inv.product_id, invoice_id=inv_id,
                             detail="yes" if parts[0] == "tmok" else "no", created_at=now_ts()))
        if parts[0] == "tmok" and inv.product_id:
            # متن نظر از رویداد testimonial همین خرید خوانده می‌شود؛ نظر در انتظار تأیید مالک می‌ماند.
            latest = (await s.execute(
                select(AnalyticsEvent).where(
                    AnalyticsEvent.user_id == cb.from_user.id,
                    AnalyticsEvent.invoice_id == inv_id,
                    AnalyticsEvent.event_name == "testimonial")
                .order_by(AnalyticsEvent.id.desc()).limit(1))).scalars().first()
            exists = (await s.execute(
                select(ProductReview.id).where(
                    ProductReview.product_id == inv.product_id,
                    ProductReview.user_id == cb.from_user.id).limit(1))).first()
            if latest is not None and exists is None:
                review_comment = (latest.detail or "")[:1000]
                review = ProductReview(
                    product_id=inv.product_id, user_id=cb.from_user.id,
                    comment=review_comment or None,
                    status="PENDING", is_anonymous=True, created_at=now_ts())
                s.add(review)
                await s.flush()
                review_id = review.id
        await s.commit()
    if review_id is not None:
        oid = owner_id()
        if oid is not None:
            try:
                await cb.bot.send_message(
                    oid,
                    f"💬 نظر تازه خریدار برای «{product.name if product else inv.product_id}»:\n\n"
                    f"«{review_comment}»\n\n"
                    "منتشر شود؟",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="✅ تأیید انتشار", callback_data=f"revmod:a:{review_id}"),
                        InlineKeyboardButton(text="❌ رد نظر", callback_data=f"revmod:r:{review_id}"),
                    ]]))
            except Exception:  # noqa: BLE001 - خبر مالک فرعی است؛ نظر در دیتابیس امن است
                pass
    await cb.answer("ثبت شد؛ ممنون از همراهی‌تان 🌿", show_alert=True)
