"""خرید محصول دیجیتال با USDT: /shop (لیست) و /buy <شناسه> [شبکه] (صورتحساب)."""
from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from sqlalchemy import select

from database import Product, get_session
from payments.networks import load_networks
from payments.service import INVOICE_TTL_SECS, create_invoice
from payments.usdt import PaymentError, format_micro

router = Router()

NETWORK_TITLES = {"bsc": "BSC (BNB Smart Chain)"}


@router.message(Command("shop"))
async def cmd_shop(message: Message) -> None:
    nets = load_networks()
    if not nets:
        await message.answer("فروشگاه پرداخت فعال نیست.")
        return
    async with get_session() as s:
        rows = (await s.execute(
            select(Product).where(
                Product.active.is_(True),
                Product.product_type == "digital",
                Product.price_usdt_micro.is_not(None),
            ).order_by(Product.id)
        )).scalars().all()
    if not rows:
        await message.answer("هنوز محصولی برای فروش ثبت نشده است.")
        return
    lines = []
    for p in rows:
        ver = f" · نسخه {p.version}" if p.version else ""
        lines.append(f"{p.id}. {p.name}{ver} — {format_micro(p.price_usdt_micro)} USDT")
    await message.answer(
        "🛍 محصولات دیجیتال:\n\n" + "\n".join(lines)
        + "\n\nبرای خرید: /buy شناسه  (مثلاً /buy 1)"
    )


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
            base_micro=product.price_usdt_micro,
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
