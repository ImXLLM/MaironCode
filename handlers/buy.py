"""خرید محصول دیجیتال با USDT: /shop (لیست) و /buy <شناسه> [شبکه] (صورتحساب)."""
from pathlib import Path

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import FSInputFile, InputMediaPhoto, Message
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from database import Product, ProductImage, get_session
from handlers.card import format_card, product_fields
from payments.networks import load_networks
from payments.catalog import effective_price_micro
from payments.service import INVOICE_TTL_SECS, create_invoice
from payments.usdt import PaymentError, format_micro

router = Router()

NETWORK_TITLES = {"bsc": "BSC (BNB Smart Chain)"}


async def _gallery_sources(product: Product) -> list:
    """عکس‌های محصول به ترتیب: کاور، سپس گالری. مسیر محلی اگر باشد، وگرنه شناسه‌ی تلگرام."""
    def src(path, file_id):
        if path and Path(path).exists():
            return FSInputFile(path)
        return file_id

    sources = []
    cover = src(product.image_path, product.image_file_id)
    if cover:
        sources.append(cover)
    async with get_session() as s:
        extras = (await s.execute(
            select(ProductImage).where(ProductImage.product_id == product.id)
            .order_by(ProductImage.position)
        )).scalars().all()
    for img in extras:
        candidate = src(img.image_path, img.image_file_id)
        if candidate:
            sources.append(candidate)
    return sources[:10]


async def send_product_card(message: Message, product: Product, category_name: str | None) -> None:
    text = format_card(product_fields(product, category_name))
    sources = await _gallery_sources(product)
    if not sources:
        await message.answer(text)
    elif len(sources) == 1:
        await message.answer_photo(photo=sources[0], caption=text[:1024])
    else:
        media = [
            InputMediaPhoto(media=src, caption=text[:1024] if i == 0 else None)
            for i, src in enumerate(sources)
        ]
        await message.answer_media_group(media=media)


async def _digital_rows(extra_where=None) -> list[tuple[Product, str | None]]:
    stmt = select(Product).options(selectinload(Product.category)).where(
        Product.active.is_(True),
        Product.product_type == "digital",
        Product.price_usdt_micro.is_not(None),
    )
    if extra_where is not None:
        stmt = stmt.where(extra_where)
    async with get_session() as s:
        rows = (await s.execute(stmt.order_by(Product.id))).scalars().all()
    return [(p, p.category.name if p.category else None) for p in rows]


async def send_digital_catalog(message: Message) -> None:
    """فهرست محصولات دیجیتال: هر محصول با عکس، توضیح، قیمت و دستور خرید."""
    if not load_networks():
        await message.answer("فروشگاه پرداخت فعال نیست.")
        return
    rows = await _digital_rows()
    if not rows:
        await message.answer("هنوز محصولی برای فروش ثبت نشده است.")
        return
    for product, category in rows:
        await send_product_card(message, product, category)


async def find_digital(query: str) -> list[tuple[Product, str | None]]:
    """محصولات دیجیتال که نام، توضیح یا برچسبشان شامل query است."""
    q = query.strip()
    if not q:
        return []
    pattern = f"%{q}%"
    return await _digital_rows(or_(
        Product.name.ilike(pattern), Product.description.ilike(pattern), Product.tags.ilike(pattern),
    ))


async def search_digital(message: Message, query: str) -> None:
    """نتیجه‌ی جستجو را با کارت محصول نشان می‌دهد."""
    q = query.strip()
    if not q:
        await message.answer("فرمت: /search کلمه  (مثلاً /search پایتون)")
        return
    rows = await find_digital(q)
    if not rows:
        await message.answer(f"محصولی برای «{q}» پیدا نشد.")
        return
    await message.answer(f"🔍 {len(rows)} نتیجه برای «{q}»:")
    for product, category in rows[:10]:
        await send_product_card(message, product, category)


@router.message(Command("search"))
async def cmd_search(message: Message, command: CommandObject) -> None:
    await search_digital(message, command.args or "")


@router.message(Command("shop"))
async def cmd_shop(message: Message) -> None:
    await send_digital_catalog(message)


@router.message(Command("buy"))
async def cmd_buy(message: Message, command: CommandObject) -> None:
    args = (command.args or "").split()
    if not args or not args[0].isdigit():
        await message.answer("فرمت درست: /buy شناسه_محصول  (مثلاً /buy 1)")
        return

    nets = load_networks()
    if not nets:
        await message.answer("فروشگاه پرداخت فعال نیست.")
        return
    net_key = args[1].lower() if len(args) > 1 else next(iter(nets))
    net = nets.get(net_key)
    if net is None:
        await message.answer(f"شبکه‌ی «{net_key}» فعال نیست. شبکه‌های فعال: {', '.join(nets)}")
        return

    async with get_session() as s:
        product = await s.get(Product, int(args[0]))
    if (
        product is None or not product.active or product.product_type != "digital"
        or product.price_usdt_micro is None
    ):
        await message.answer("این محصول برای فروش در دسترس نیست. لیست را با /shop ببینید.")
        return

    token = net.tokens[0]
    try:
        inv = await create_invoice(
            user_id=message.from_user.id,
            base_micro=effective_price_micro(product),
            net=net,
            token=token,
            product_id=product.id,
        )
    except PaymentError as exc:
        await message.answer(f"⚠️ {exc}")
        return

    minutes = INVOICE_TTL_SECS // 60
    await message.answer(
        "🧾 صورتحساب شما\n\n"
        f"📦 محصول: {product.name}\n"
        f"💰 مبلغ دقیق: {format_micro(inv.expected_micro)} {token.symbol}\n"
        f"🔗 شبکه: {NETWORK_TITLES.get(net.key, net.key)}\n"
        f"📥 آدرس: {net.deposit_address}\n\n"
        f"⚠️ دقیقاً همین مبلغ را (با همین اعشار) و فقط روی شبکه‌ی {net.key.upper()} و توکن {token.symbol} بفرستید.\n"
        f"مبلغ‌های دیگر یا شبکه‌ی دیگر پذیرفته نمی‌شوند.\n\n"
        f"⏳ مهلت پرداخت: {minutes} دقیقه\n"
        f"پس از تأیید شبکه، فایل به‌صورت خودکار برایتان ارسال می‌شود."
    )
