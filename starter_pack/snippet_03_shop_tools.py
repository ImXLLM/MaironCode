"""ابزارهای فروشگاه — تبدیلِ نیاز کاربر به تسکِ قابل اجرا.

هر تابعی یک «ابزار» است که می‌تواند توسط مدل از طریق function-calling
خوانده شود. این توالی، پرانده‌ی اصلیِ «تسک‌های ارسالی کاربر» است.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select

from snippet_02_database import (
    Order,
    OrderItem,
    Product,
    get_session,
)


def tool_schema(name: str, description: str, properties: dict, required: list) -> dict:
    """ساخت schema JSON برای یک ابزار (برای function-calling)."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


# --- schemas ابزارها (به مدل ارائه می‌شود) ---
PRODUCT_PROPERTIES = {
    "query": {
        "type": "string",
        "description": "متن برای جستجو در نام و توضیح محصول",
    }
}

TOOLS_SCHEMA = [
    tool_schema(
        "search_products",
        "جستجوی محصولات فروشگاه با متن دلخواه. برای پیدا کردن محصول مورد نظر کاربر استفاده می‌شود.",
        PRODUCT_PROPERTIES,
        ["query"],
    ),
    tool_schema(
        "get_product",
        "اطلاعات کامل یک محصول (قیمت، موجودی، توضیح) را نمایش می‌دهد.",
        {
            "product_id": {"type": "integer", "description": "شناسه‌ی محصول"}
        },
        ["product_id"],
    ),
    tool_schema(
        "place_order",
        "ثبت سفارش برای کاربر. می‌تواند یک یا چند محصول با تعداد مشخص سفارش کند.",
        {
            "items": {
                "type": "array",
                "description": "لیست محصولات سفارش‌شده",
                "items": {
                    "type": "object",
                    "properties": {
                        "product_id": {"type": "integer"},
                        "quantity": {"type": "integer"},
                    },
                    "required": ["product_id", "quantity"],
                },
            },
            "address": {"type": "string", "description": "آدرس ارسال (اختیاری)"},
        },
        ["items"],
    ),
]


# --- اجرای ابزارها ---
async def search_products(session, query: str) -> str:
    """جستجوی محصولات بر اساس متن."""
    stmt = select(Product).where(
        Product.active == True,
        (Product.name.contains(query)) | (Product.description.contains(query)),
    )
    products = (await session.execute(stmt)).scalars().all()
    if not products:
        return f"هیچ محصولی برای «{query}» یافت نشد."
    lines = [f"{p.id}. {p.name} — {p.price} {p.currency} (موجودی: {p.stock})" for p in products]
    return "\n".join(lines)


async def get_product(session, product_id: int) -> str:
    """اطلاعات کامل یک محصول."""
    product = await session.get(Product, product_id)
    if not product:
        return f"محصول با شناسه‌ی {product_id} یافت نشد."
    return (
        f"📦 {product.name}\n"
        f"قیمت: {product.price} {product.currency}\n"
        f"موجودی: {product.stock}\n"
        f"توضیح: {product.description or '—'}"
    )


async def place_order(
    session, items: list[dict], user_id: int, address: Optional[str] = None
) -> str:
    """ثبت سفارش و محاسبه قیمت کل."""
    total = 0.0
    lines = []
    for item in items:
        pid = int(item["product_id"])
        qty = int(item["quantity"])
        product = await session.get(Product, pid)
        if not product:
            lines.append(f"⚠️ {pid}: محصول یافت نشد.")
            continue
        if product.stock < qty:
            lines.append(f"⚠️ {product.name}: موجودی کافی نیست (موجودی: {product.stock}).")
            continue
        total += product.price * qty
        lines.append(f"✅ {product.name} × {qty} = {product.price * qty} {product.currency}")
    if not any(l.startswith("✅") for l in lines):
        return "❌ سفارش ثبت نشد. بررسی کن که محصولات موجود و تعداد کافی باشند."

    order = Order(
        user_id=user_id,
        total_price=total,
        shipping_address=address,
    )
    session.add(order)
    await session.flush()
    for item in items:
        pid = int(item["product_id"])
        qty = int(item["quantity"])
        product = await session.get(Product, pid)
        if product and product.stock >= qty:
            session.add(
                OrderItem(
                    order_id=order.id,
                    product_id=pid,
                    quantity=qty,
                    unit_price=product.price,
                )
            )
            product.stock -= qty
    return (
        f"🧾 سفارش ثبت شد!\n" + "\n".join(lines) + f"\n💰 کل: {total:.2f}"
    )


# نسخه‌ی غیرهمزمان که session می‌گیرد (برای استفاده در handler)
async def run_tool(session, name: str, args: dict) -> str:
    """اجرا کردن ابزار بر اساس نام و آرگومان‌ها."""
    if name == "search_products":
        return await search_products(session, args.get("query", ""))
    if name == "get_product":
        return await get_product(session, int(args.get("product_id", 0)))
    if name == "place_order":
        return await place_order(
            session,
            args.get("items", []),
            user_id=args.get("user_id", 0),
            address=args.get("address"),
        )
    return f"ابزاری به نام «{name}» وجود ندارد."
