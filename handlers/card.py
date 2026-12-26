"""کارت نمایش محصول: یک قالب برای فروشگاه، پیش‌نمایش مالک و فهرست مدیریت."""
from __future__ import annotations

from typing import Any, Optional

from payments.usdt import format_micro


def pretty_usdt(micro: int) -> str:
    """۲۵٫۰۰۰۰۰۰ را به ۲۵ تبدیل می‌کند."""
    return format_micro(micro).rstrip("0").rstrip(".")


def tags_line(tags: Optional[str]) -> str:
    items = [t.strip().replace(" ", "_") for t in (tags or "").split(",") if t.strip()]
    return " ".join(f"#{t}" for t in items)


def format_card(f: dict[str, Any]) -> str:
    head = f"🛍 {f['id']}. {f['name']}" if f.get("id") is not None else f"🛍 {f['name']}"
    if f.get("version"):
        head += f" · نسخه {f['version']}"
    lines = [head]
    if f.get("sale_text"):
        lines.append(f"💰 {f['sale_text']} USDT  (قبلاً {f['price_text']} USDT)")
    else:
        lines.append(f"💰 {f['price_text']} USDT")
    if f.get("category"):
        lines.append(f"🗂 {f['category']}")
    if f.get("license"):
        lines.append(f"📜 لایسنس: {f['license']}")
    if f.get("description"):
        lines.append(f"\n{f['description']}")
    tags = tags_line(f.get("tags"))
    if tags:
        lines.append(f"\n{tags}")
    if f.get("id") is not None:
        lines.append(f"\nخرید: /buy {f['id']}")
    return "\n".join(lines)


def product_fields(p, category_name: Optional[str] = None) -> dict[str, Any]:
    """فیلدهای کارت از یک ردیف Product."""
    sale = p.sale_price_usdt_micro
    return {
        "id": p.id,
        "name": p.name,
        "version": p.version,
        "license": p.license_text,
        "description": p.description,
        "category": category_name,
        "tags": p.tags,
        "price_text": pretty_usdt(p.price_usdt_micro or 0),
        "sale_text": pretty_usdt(sale) if sale else None,
    }
