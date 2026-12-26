"""MCP server (read-only) برای کاتالوگ محصولات فروشگاه.

هر ایجنت MCP-ساز (Claude Desktop، Cursor، ...) با داشتن این سرور می‌تواند
دسته‌بندی‌ها و محصولات فروشگاه را بخواند. این سرور **فقط خواندنی** است:
ابزاری برای تغییر موجودی، ثبت سفارش یا دیدن اطلاعات خریداران ندارد.

اجرا:
    python mcp_server.py                 # transport = stdio (برای Claude Desktop / Cursor)
    MCP_TRANSPORT=streamable-http python mcp_server.py   # HTTP روی MCP_HOST:$PORT (پیش‌فرض 127.0.0.1:8001)
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import or_, select

from database import Category, Product, get_session, init_db

mcp = FastMCP(
    "MaironShop",
    instructions=(
        "کاتالوگ فروشگاه. ابتدا با list_categories دسته‌ها را ببین، سپس با "
        "list_products یا search_products محصولات را پیدا کن و با get_product "
        "جزئیات یک محصول را بگیر. این ابزارها فقط خواندنی‌اند."
    ),
    # پیش‌فرض فقط localhost؛ MCP بدون احراز هویت نباید روی همه‌ی اینترفیس‌ها باز شود
    host=os.getenv("MCP_HOST", "127.0.0.1"),
    port=int(os.getenv("PORT", "8001")),
)


def _product_dict(product: Product, category_name: str | None) -> dict[str, Any]:
    return {
        "id": product.id,
        "name": product.name,
        "description": product.description or "",
        "price": product.price,
        "currency": product.currency,
        "stock": product.stock,
        "in_stock": (product.stock or 0) > 0,
        "category": category_name,
        "product_type": product.product_type,
        "price_usdt": (product.price_usdt_micro / 1_000_000) if product.price_usdt_micro else None,
        "version": product.version,
        "license": product.license_text,
        "image_file_id": product.image_file_id,
    }


@mcp.tool()
async def list_categories() -> list[dict[str, Any]]:
    """لیست دسته‌بندی‌های فروشگاه همراه با توضیح هر دسته."""
    async with get_session() as session:
        rows = (await session.execute(select(Category).order_by(Category.name))).scalars().all()
        return [{"id": c.id, "name": c.name, "description": c.description or ""} for c in rows]


@mcp.tool()
async def list_products(
    category: str | None = None,
    in_stock_only: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """لیست محصولات فعال.

    Args:
        category: (اختیاری) نام دسته، مثلا «کتاب». فیلتر دقیق روی نام دسته.
        in_stock_only: اگر True باشد فقط محصولات با موجودی > 0 برگردانده می‌شوند.
        limit: حداکثر تعداد نتایج (۱ تا ۲۰۰).
    """
    limit = max(1, min(limit, 200))
    stmt = (
        select(Product, Category.name)
        .outerjoin(Category, Product.category_id == Category.id)
        .where(Product.active.is_(True))
    )
    if category:
        stmt = stmt.where(Category.name == category)
    if in_stock_only:
        stmt = stmt.where(Product.stock > 0)
    stmt = stmt.order_by(Product.id).limit(limit)

    async with get_session() as session:
        rows = (await session.execute(stmt)).all()
        return [_product_dict(p, cat) for p, cat in rows]


@mcp.tool()
async def search_products(query: str, limit: int = 20) -> list[dict[str, Any]]:
    """جستجوی محصولات فعال بر اساس نام یا توضیح.

    Args:
        query: عبارت جستجو (حساس به بزرگی/کوچکی حروف لاتین نیست).
        limit: حداکثر تعداد نتایج (۱ تا ۱۰۰).
    """
    query = (query or "").strip()
    if not query:
        return []
    limit = max(1, min(limit, 100))
    pattern = f"%{query}%"
    stmt = (
        select(Product, Category.name)
        .outerjoin(Category, Product.category_id == Category.id)
        .where(
            Product.active.is_(True),
            or_(Product.name.ilike(pattern), Product.description.ilike(pattern)),
        )
        .order_by(Product.id)
        .limit(limit)
    )
    async with get_session() as session:
        rows = (await session.execute(stmt)).all()
        return [_product_dict(p, cat) for p, cat in rows]


@mcp.tool()
async def get_product(product_id: int) -> dict[str, Any]:
    """جزئیات یک محصول بر اساس شناسه‌اش (شناسه‌ای که در لیست‌ها دیده می‌شود).

    اگر محصول وجود نداشته باشد یا غیرفعال باشد، پیام خطا برمی‌گرداند.
    """
    stmt = (
        select(Product, Category.name)
        .outerjoin(Category, Product.category_id == Category.id)
        .where(Product.id == product_id, Product.active.is_(True))
    )
    async with get_session() as session:
        row = (await session.execute(stmt)).first()
    if row is None:
        return {"error": f"محصول با شناسه {product_id} یافت نشد."}
    product, cat = row
    return _product_dict(product, cat)


async def _startup() -> None:
    # اطمینان از وجود جدول‌ها (اگر سرور قبل از بات اجرا شده باشد)
    await init_db()


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def assert_bind_allowed(transport: str, host: str) -> None:
    """MCP احراز هویت ندارد؛ روی شبکه‌ی باز فقط با بایند لوکال (یا stdio) مجاز است (فاز ۹)."""
    if transport in ("streamable-http", "http") and host not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"MCP با transport={transport} روی {host} ممنوع است: این سرور احراز هویت ندارد. "
            "فقط لوکال اجرا شود (MCP_HOST=127.0.0.1) یا با stdio."
        )


def main() -> None:
    asyncio.run(_startup())
    transport = os.getenv("MCP_TRANSPORT", "stdio")
    assert_bind_allowed(transport, os.getenv("MCP_HOST", "127.0.0.1"))
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport in ("streamable-http", "http"):
        mcp.run(transport="streamable-http")
    else:
        raise SystemExit(f"MCP_TRANSPORT نامعتبر است: {transport}")


if __name__ == "__main__":
    main()
