"""UI دکمه‌ای برای خریدار — منو و مسیرهای ساده برای خرید.

استفاده از ReplyKeyboardMarkup (دکمه‌ها زیر پیام) برای ساده‌ترین
تجربه. جریان:

    منو اصلی → جستجو / لیست محصول / سبد خرید / سفارشات / منو
"""
from __future__ import annotations

from typing import Dict, List

from sqlalchemy import or_, select

from aiogram import Router, F
from aiogram.types import (
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from database import Order, OrderItem, Product, get_session

router = Router()

# ===== سبد خرید در حافظه (به ازای هر کاربر) =====
_carts: Dict[int, List[dict]] = {}

# ===== وضعیت جاری هر کاربر (برای مسیرها) =====
_states: Dict[int, str] = {}


def _get_cart(user_id: int) -> List[dict]:
    return _carts.setdefault(user_id, [])


def _set_state(user_id: int, state: str) -> None:
    _states[user_id] = state


def _get_state(user_id: int) -> str:
    return _states.get(user_id, "menu")


def clear_cart(user_id: int) -> None:
    """پاک‌سازی سبد و وضعیت کاربر (برای /start)."""
    _carts.pop(user_id, None)
    _states.pop(user_id, None)


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    """کیورد منو اصلی با دکمه‌های ساده."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🏠 منو")],
            [KeyboardButton(text="🔍جستجو")],
            [KeyboardButton(text="📋محصولات")],
            [KeyboardButton(text="🛒 سبد خرید")],
            [KeyboardButton(text="📦 سفارشات من")],
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


# ===== هندلرهای دکمه‌های منو =====

@router.message(F.text == "🏠 منو")
async def btn_home(message: Message) -> None:
    _set_state(message.from_user.id, "menu")
    await message.answer(
        "🏠 **منو اصلی**\nبرای خرید از دکمه‌ها استفاده کن:\n"
        "• 🔍جستجو — محصول خود را پیدا کن\n"
        "• 📋محصولات — لیست همه محصولات\n"
        "• 🛒سبد خرید — محصولات انتخاب‌شده\n"
        "• 📦سفارشات من — وضعیت سفارش‌ها",
        reply_markup=main_menu_keyboard(),
    )


@router.message(F.text == "🔍جستجو")
async def btn_search(message: Message) -> None:
    _set_state(message.from_user.id, "search")
    await message.answer(
        "🔍 **جستجوی محصول**\n"
        "نام محصولی را که می‌خواهی پیدا کنی بنویس:",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(F.text == "📋محصولات")
async def btn_products(message: Message) -> None:
    # فروشگاه فعلی فقط دیجیتال است؛ همان فهرست /shop (با عکس و توضیح) را نشان بده
    from handlers.buy import send_digital_catalog
    await send_digital_catalog(message)


@router.message(F.text == "🛒 سبد خرید")
async def btn_cart(message: Message) -> None:
    _set_state(message.from_user.id, "cart")
    await _show_cart(message)


@router.message(F.text == "📦 سفارشات من")
async def btn_orders(message: Message) -> None:
    _set_state(message.from_user.id, "orders")
    await _show_orders(message)


# ===== نمایش لیست محصولات =====
async def _show_products(message: Message) -> None:
    async with get_session() as session:
        products = (
            await session.execute(
                select(Product).where(Product.active.is_(True))
            )
        ).scalars().all()
    if not products:
        await message.answer(
            "هیچ محصولی در فروشگاه وجود ندارد.",
            reply_markup=main_menu_keyboard(),
        )
        return
    lines = [
        f"{p.id}. {p.name} — {p.price} {p.currency} (موجودی: {p.stock})"
        for p in products
    ]
    await message.answer(
        "📋 **لیست محصولات**\n\n" + "\n".join(lines) + "\n\n"
        "برای اضافه‌کردن به سبد، شناسه‌ی محصول رو بنویس (مثلاً: 1)",
        reply_markup=main_menu_keyboard(),
    )


# ===== دستوال ساده برای ورودی متن =====
def shop_input_filter(message: Message, **kwargs) -> bool:
    """فقط پیام‌های مرتبط با فروشگاه را شکار می‌کند؛ بقیه برای هندلر چت."""
    uid = message.from_user.id if message.from_user else 0
    state = _states.get(uid, "menu")
    text = (message.text or "").strip()
    if not text:
        return False
    if text.isdigit():  # شناسه‌ی عدد (انتخاب محصول)
        return True
    if state in ("search", "products", "cart", "address"):  # در جریان فروشگاه
        return True
    if text.lower().startswith("✅"):  # کلمه‌ی ثبت سفارش
        return True
    return False


@router.message(shop_input_filter)
async def handle_free_input(message: Message) -> None:
    """دستوال متنی ساده در حالت‌های جستجو، محصولات و سبد."""
    user_id = message.from_user.id
    state = _get_state(user_id)
    text = (message.text or "").strip()

    # اگر کاربر شناسه‌ی عدد نوشت، آن محصول را به سبد اضافه می‌کنیم
    if state in ("search", "products", "menu") and text.isdigit():
        await _add_to_cart(message, int(text))
        return

    # اگر در حالت جستجو بود و متن غیرِ عدد نوشت، جستجو می‌کنیم
    if state == "search" and not text.isdigit():
        await _do_search(message, text)
        return

    # در حالت سبد، کلمه‌ی ثبت سفارش را بررسی می‌کنیم
    if state == "cart" and text.lower().startswith("✅"):
        await _checkout(message)
        return

    # در حالت آدرس، متن را آدرس می‌دانیم
    if state == "address" and text:
        await _confirm_order(message, text)
        return

    await message.answer(
        " از دکمه‌های منو استفاده کن.",
        reply_markup=main_menu_keyboard(),
    )


async def _do_search(message: Message, query: str) -> None:
    # اول محصولات دیجیتال (نام، توضیح، برچسب)؛ اگر نبود، جستجوی قبلی روی محصولات دیگر
    from handlers.buy import find_digital, send_product_card
    digital = await find_digital(query)
    if digital:
        await message.answer(f"🔍 {len(digital)} نتیجه برای «{query}»:")
        for product, category in digital[:10]:
            await send_product_card(message, product, category)
        return
    async with get_session() as session:
        products = (
            await session.execute(
                select(Product).where(
                    Product.active.is_(True),
                    or_(Product.name.contains(query), Product.description.contains(query)),
                )
            )
        ).scalars().all()
    if not products:
        await message.answer(
            f"هیچ محصولی برای «{query}» یافت نشد.",
            reply_markup=main_menu_keyboard(),
        )
        return
    lines = [
        f"{p.id}. {p.name} — {p.price} {p.currency} (موجودی: {p.stock})"
        for p in products
    ]
    await message.answer(
        "🔍 **نتیجه جستجو**\n\n" + "\n".join(lines) + "\n\n"
        "برای اضافه‌کردن به سبد، شناسه‌ی محصول رو بنویس",
        reply_markup=main_menu_keyboard(),
    )


async def _add_to_cart(message: Message, product_id: int) -> None:
    async with get_session() as session:
        product = await session.get(Product, product_id)
    if not product:
        await message.answer(
            f"⚠️ محصول {product_id} یافت نشد.",
            reply_markup=main_menu_keyboard(),
        )
        return

    cart = _get_cart(message.from_user.id)
    for item in cart:
        if item["product_id"] == product_id:
            item["quantity"] += 1
            break
    else:
        cart.append({"product_id": product_id, "quantity": 1})

    await message.answer(
        f"✅ {product.name} به سبد اضافه شد.\n"
        f"برای مشاهده‌ی سبد، دکمه‌ی 🛒سبد خرید را بزن.",
        reply_markup=main_menu_keyboard(),
    )


# ===== نمایش سبد و ثبت سفارش =====
async def _show_cart(message: Message) -> None:
    cart = _get_cart(message.from_user.id)
    if not cart:
        await message.answer(
            "🛒 سبد خرید خالی است. ابتدا محصول اضافه کن.",
            reply_markup=main_menu_keyboard(),
        )
        return

    async with get_session() as session:
        lines, total = [], 0.0
        for item in cart:
            p = await session.get(Product, item["product_id"])
            if p:
                subtotal = p.price * item["quantity"]
                total += subtotal
                lines.append(f"{p.name} × {item['quantity']} = {subtotal} {p.currency}")

    await message.answer(
        "🛒 **سبد خرید**\n\n" + "\n".join(lines) + f"\n\n💰 کل: {total:.2f}\n\n"
        "برای ثبت سفارش، کلمه «✅ثبت سفارش» را بنویس.",
        reply_markup=main_menu_keyboard(),
    )


async def _checkout(message: Message) -> None:
    if not _get_cart(message.from_user.id):
        await message.answer(
            "سبد خرید خالی است.",
            reply_markup=main_menu_keyboard(),
        )
        return
    _set_state(message.from_user.id, "address")
    await message.answer(
        "📦 **ثبت سفارش**\nآدرس ارسال را بنویس تا سفارش ثبت شود:",
        reply_markup=ReplyKeyboardRemove(),
    )


async def _confirm_order(message: Message, address: str) -> None:
    user_id = message.from_user.id
    cart = _get_cart(user_id)
    async with get_session() as session:
        total = 0.0
        lines = []
        order_items: List[tuple] = []
        for item in cart:
            p = await session.get(Product, item["product_id"])
            if p and p.stock >= item["quantity"]:
                subtotal = p.price * item["quantity"]
                total += subtotal
                lines.append(f"✅ {p.name} × {item['quantity']} = {subtotal} {p.currency}")
                p.stock -= item["quantity"]
                order_items.append((p.id, item["quantity"], p.price))
            else:
                lines.append(f"⚠️ {p.name if p else item['product_id']}: موجودی کافی نیست")

        if total > 0:
            order = Order(
                user_id=user_id,
                total_price=total,
                shipping_address=address,
                status="pending",
            )
            session.add(order)
            await session.flush()
            for pid, qty, price in order_items:
                session.add(
                    OrderItem(
                        order_id=order.id,
                        product_id=pid,
                        quantity=qty,
                        unit_price=price,
                    )
                )
            _carts[user_id] = []  # پاک‌سازی سبد
            _set_state(user_id, "menu")
            await message.answer(
                "🎉 **سفارش شما ثبت شد!**\n\n" + "\n".join(lines)
                + f"\n\n💰 کل: {total:.2f}\nوضعیت: در انتظار پرداخت",
                reply_markup=main_menu_keyboard(),
            )
        else:
            await message.answer(
                "❌ هیچ محصولی با موجودی کافی یافت نشد. سبد را بررسی کن.",
                reply_markup=main_menu_keyboard(),
            )


# ===== نمایش سفارشات کاربر =====
async def _show_orders(message: Message) -> None:
    user_id = message.from_user.id
    async with get_session() as session:
        orders = (
            await session.execute(
                select(Order)
                .where(Order.user_id == user_id)
                .order_by(Order.created_at.desc())
            )
        ).scalars().all()
    if not orders:
        await message.answer(
            "📦 هیچ سفارشی هنوز ثبت نشده.",
            reply_markup=main_menu_keyboard(),
        )
        return
    lines = []
    for o in orders:
        lines.append(
            f"#{o.id} — {o.total_price:.2f} | وضعیت: {o.status} | تاريخ: {o.created_at}"
        )
    await message.answer(
        "📦 **سفارشات شما**\n\n" + "\n".join(lines),
        reply_markup=main_menu_keyboard(),
    )
