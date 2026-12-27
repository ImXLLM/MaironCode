"""خرید محصول دیجیتال با USDT: /shop (لیست) و /buy <شناسه> [شبکه] (صورتحساب)."""
import asyncio
import hashlib
import html
import logging
import zipfile
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from database import Product, ProductImage, get_session, record_analytics_event
from handlers.card import format_card, product_fields
from handlers.keyboards import AiChat, ai_keyboard
from payments.catalog import effective_price_micro
from payments.models import Invoice
from payments.networks import load_networks
from payments.service import create_invoice, verify_tx_hash
from payments.usdt import PaymentError, format_micro
from timeutil import fmt_local, fmt_remaining, now_ts

router = Router()
log = logging.getLogger("buy")


class PayHash(StatesGroup):
    """خریدار هش تراکنش را برای صورتحساب مشخصی می‌فرستد."""
    waiting = State()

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


def buy_keyboard(product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 خرید با USDT", callback_data=f"buy:{product_id}")],
        [InlineKeyboardButton(text="📋 جزئیات فایل", callback_data=f"pdet:{product_id}"),
         InlineKeyboardButton(text="🤖 سوال درباره این محصول", callback_data=f"pai:{product_id}")],
    ])


def _local_size(product: Product) -> int | None:
    if product.file_path:
        try:
            return Path(product.file_path).stat().st_size
        except OSError:
            return None
    return product.file_size


def _zip_listing(path: Path, limit: int = 15) -> tuple[list[str], int] | None:
    """فهرست فایل‌های داخل ZIP (فقط نام‌ها)؛ اگر فایل زیپ نباشد None."""
    try:
        if not zipfile.is_zipfile(path):
            return None
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
        return names[:limit], len(names)
    except (OSError, zipfile.BadZipFile):
        return None


def _sha256_prefix(path: Path, length: int = 12) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:length]
    except OSError:
        return None


def _fmt_mb(size: int | None) -> str:
    if size is None:
        return "نامشخص"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1_000_000:.1f} MB"


async def send_product_card(message: Message, product: Product, category_name: str | None) -> None:
    """کارت محصول با عکس و دکمه‌ی خرید. آلبوم عکس دکمه نمی‌گیرد، پس دکمه پیام جدا می‌شود."""
    await record_analytics_event(message.from_user.id, "product_view", product_id=product.id)
    text = format_card(product_fields(product, category_name))[:4000]  # سقف پیام تلگرام
    sources = await _gallery_sources(product)
    kb = buy_keyboard(product.id)
    if not sources:
        await message.answer(text, reply_markup=kb)
    elif len(sources) == 1:
        await message.answer_photo(photo=sources[0], caption=text[:1024], reply_markup=kb)
    else:
        media = [
            InputMediaPhoto(media=src, caption=text[:1024] if i == 0 else None)
            for i, src in enumerate(sources)
        ]
        await message.answer_media_group(media=media)
        await message.answer("👇 برای خرید:", reply_markup=kb)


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
    # % و _ و \ خود کاربر باید لفظی جستجو شوند، نه wildcard
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    return await _digital_rows(or_(
        Product.name.ilike(pattern, escape="\\"),
        Product.description.ilike(pattern, escape="\\"),
        Product.tags.ilike(pattern, escape="\\"),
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
    net_key = args[1].lower() if len(args) > 1 else None
    await start_purchase(message.answer, message.from_user.id, int(args[0]), net_key)


@router.callback_query(F.data.startswith("buy:"))
async def on_buy_button(cb: CallbackQuery) -> None:
    """کلیک «🛒 خرید با USDT». هر کلیک لاگ می‌شود و هر خطا به کاربر گزارش می‌شود."""
    log.info("buy button clicked: user=%s data=%s", cb.from_user.id, cb.data)
    try:
        await cb.answer()
    except Exception:
        log.exception("answer_callback_query failed")
    try:
        product_id = int(cb.data.split(":", 1)[1])
        await start_purchase(cb.message.answer, cb.from_user.id, product_id, None)
    except Exception:
        log.exception("buy button failed: data=%s", cb.data)
        await cb.message.answer("⚠️ ساخت صورتحساب انجام نشد. دوباره تلاش کنید، یا به مالک خبر دهید.")


async def _fetch_digital_product(product_id: int) -> Product | None:
    async with get_session() as s:
        product = await s.get(Product, product_id)
    if product is None or not product.active or product.product_type != "digital":
        return None
    return product


@router.callback_query(F.data.startswith("pdet:"))
async def on_product_details(cb: CallbackQuery) -> None:
    """شناسنامه واقعی فایل از روی همان فایل روی دیسک: حجم، محتویات ZIP و هش کوتاه."""
    try:
        product_id = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    product = await _fetch_digital_product(product_id)
    if product is None:
        await cb.answer("این محصول در دسترس نیست.", show_alert=True)
        return
    await cb.answer()
    await record_analytics_event(cb.from_user.id, "product_details", product_id=product.id)
    size = _local_size(product)
    path = Path(product.file_path) if product.file_path else None
    listing = await asyncio.to_thread(_zip_listing, path) if path is not None else None
    sha = await asyncio.to_thread(_sha256_prefix, path) if path is not None else None
    fmt = "ZIP" if (path is not None and path.suffix.lower() == ".zip") or listing else "فایل دیجیتال"
    lines = [
        f"📋 جزئیات فایل: {product.name}",
        f"▫️ فرمت: {fmt} | حجم: {_fmt_mb(size)}",
    ]
    if product.version:
        lines.append(f"▫️ نسخه: {product.version}")
    if product.license_text:
        lines.append(f"▫️ لایسنس: {product.license_text}")
    if listing is not None:
        names, total = listing
        lines.append(f"▫️ محتویات بسته ({total} فایل):")
        lines.extend(f"• {name}" for name in names)
        if total > len(names):
            lines.append(f"… و {total - len(names)} فایل دیگر")
    else:
        lines.append("▫️ محتویات بسته: بعد از خرید داخل فایل راهنما مشخص است.")
    if sha:
        lines.append(f"▫️ هش فایل (SHA-256): {sha}…")
    await cb.message.answer("\n".join(lines))


@router.callback_query(F.data.startswith("pai:"))
async def on_product_ai(cb: CallbackQuery, state: FSMContext) -> None:
    """بازکردن چت AI با کانتکست همین محصول (خریدار قبل از خرید سؤال می‌پرسد)."""
    try:
        product_id = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    product = await _fetch_digital_product(product_id)
    if product is None:
        await cb.answer("این محصول در دسترس نیست.", show_alert=True)
        return
    await cb.answer()
    await state.set_state(AiChat.active)
    await state.update_data(ai_product_id=product.id)
    await record_analytics_event(cb.from_user.id, "ai_product_opened", product_id=product.id)
    await cb.message.answer(
        f"🤖 درباره «{product.name}» بپرسید؛ پاسخ بر اساس مشخصات همین محصول است.\n"
        "برای خروج «🔙 بازگشت به منو» را بزنید.",
        reply_markup=ai_keyboard(),
    )


async def start_purchase(answer, user_id: int, product_id: int, net_key: str | None) -> None:
    """صورتحساب می‌سازد و برای کاربر می‌فرستد؛ هم از /buy و هم از دکمه‌ی خرید."""
    nets = load_networks()
    if not nets:
        await answer("فروشگاه پرداخت فعال نیست.")
        return
    key = net_key or next(iter(nets))
    net = nets.get(key)
    if net is None:
        await answer(f"شبکه‌ی «{key}» فعال نیست. شبکه‌های فعال: {', '.join(nets)}")
        return

    async with get_session() as s:
        product = await s.get(Product, product_id)
    if (
        product is None or not product.active or product.product_type != "digital"
        or product.price_usdt_micro is None
    ):
        await answer("این محصول برای فروش در دسترس نیست. لیست را با /shop ببینید.")
        return

    token = net.tokens[0]
    try:
        inv = await create_invoice(
            user_id=user_id,
            base_micro=effective_price_micro(product),
            net=net,
            token=token,
            product_id=product.id,
        )
    except PaymentError as exc:
        await answer(f"⚠️ {exc}")
        return
    await record_analytics_event(user_id, "invoice_created", product_id=product.id, invoice_id=inv.id)

    await answer(_invoice_text(product, inv, net, token), reply_markup=pay_keyboard(inv.id), parse_mode="HTML")


def _invoice_text(product: Product, inv, net, token) -> str:
    """متن صورتحساب با مبلغ/آدرس کپی‌پذیر و هشدار روشن کارمزد صرافی (HTML تلگرام)."""
    return (
        "🧾 صورتحساب شما\n\n"
        f"📦 محصول: {html.escape(product.name)}\n"
        f"💰 مبلغ دقیق: <code>{format_micro(inv.expected_micro)} {html.escape(token.symbol)}</code>\n"
        f"🔗 شبکه: {html.escape(NETWORK_TITLES.get(net.key, net.key))}\n"
        f"📥 آدرس: <code>{html.escape(net.deposit_address)}</code>\n\n"
        f"⚠️ دقیقاً همین مبلغ (با همین اعشار) را فقط روی شبکه‌ی {html.escape(net.key.upper())} و توکن {html.escape(token.symbol)} بفرستید.\n"
        "مبلغ‌های دیگر یا شبکه‌ی دیگر پذیرفته نمی‌شوند.\n"
        "💡 مبلغی که به کیف پول فروشگاه می‌رسد باید دقیقاً همین باشد؛ اگر از صرافی می‌فرستید، کارمزد از مبلغ کم می‌شود — کارمزد را اضافه کنید یا اول به کیف پول شخصی منتقل کنید.\n\n"
        f"🔖 کد پیگیری: <code>{html.escape(inv.tracking_code or '—')}</code>\n"
        f"⏳ مهلت پرداخت تا {fmt_local(inv.expires_at, with_zone=True)} ({fmt_remaining(inv.expires_at - now_ts())} مانده)\n\n"
        "بعد از پرداخت، دکمه‌ی «📤 ارسال هش تراکنش» را بزنید و هش (TxHash) را بفرستید.\n"
        "فایل بعد از تأیید شبکه برایتان ارسال می‌شود.\n"
        "⚠️ پرداخت رمزارزی برگشت‌ناپذیر است؛ قبل از ارسال، آدرس و شبکه BSC را دقیق بررسی کنید. "
        "اگر فایل دریافتی مشکل فنی داشت، پشتیبانی آن را اصلاح یا جایگزین می‌کند.\n"
        "اگر پرداخت اشتباه انجام شد، «🆘 مشکل دارم» را بزنید و کد پیگیری بگیرید."
    )


def pay_keyboard(invoice_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 ارسال هش تراکنش", callback_data=f"pay:{invoice_id}"),
         InlineKeyboardButton(text="🆘 مشکل دارم", callback_data=f"iss:{invoice_id}")],
        [InlineKeyboardButton(text="💡 راهنمای پرداخت از صرافی/ولت", callback_data=f"payhelp:{invoice_id}")],
    ])


@router.callback_query(F.data.startswith("pay:"))
async def on_pay_button(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        invoice_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        return
    await state.set_state(PayHash.waiting)
    await state.update_data(invoice_id=invoice_id)
    await cb.message.answer(
        "هش تراکنش (TxHash) را بفرستید؛ یک رشته‌ی ۶۶ کاراکتری که با 0x شروع می‌شود.\n"
        "برای لغو: /cancel"
    )


@router.callback_query(F.data.startswith("payhelp:"))
async def on_pay_help(cb: CallbackQuery) -> None:
    await cb.answer()
    await cb.message.answer(
        "💡 راهنمای پرداخت بدون اشتباه:\n"
        "۱) در کیف پول/صرافی، توکن USDT را انتخاب کنید.\n"
        "۲) شبکه را دقیقاً روی BSC (BEP-20) بگذارید؛ شبکه اشتباه یعنی از دست رفتن پول.\n"
        "۳) مبلغ و آدرس صورتحساب را با لمس روی متن کپی کنید و دقیقاً همان را بفرستید.\n"
        "۴) اگر از صرافی می‌فرستید، کارمزد برداشت ممکن است از مبلغ کم شود؛ طوری بفرستید که مبلغ رسیده به کیف پول فروشگاه دقیقاً مبلغ صورتحساب باشد.\n"
        "۵) بعد از ارسال، از رسید تراکنش هش (TxHash) را کپی کنید و با دکمه «📤 ارسال هش تراکنش» همین‌جا بفرستید."
    )


@router.message(PayHash.waiting, F.text)
async def on_tx_hash(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    try:
        outcome = await verify_tx_hash(
            user_id=message.from_user.id,
            invoice_id=data["invoice_id"],
            tx_hash=message.text,
            nets=load_networks(),
        )
    except PaymentError as exc:
        await record_analytics_event(message.from_user.id, "tx_failed", invoice_id=data.get("invoice_id"),
                                     detail=str(exc)[:160])
        await message.answer(f"⚠️ {exc}\nهش درست را دوباره بفرستید، یا /cancel.")
        return
    except Exception:
        log.exception("verify_tx_hash failed for invoice %s", data.get("invoice_id"))
        await record_analytics_event(message.from_user.id, "tx_failed", invoice_id=data.get("invoice_id"),
                                     detail="verify_error")
        await message.answer("⚠️ بررسی تراکنش انجام نشد. دوباره تلاش کنید یا به مالک خبر دهید.")
        return
    if outcome.state == "detected":
        await state.clear()
        await record_analytics_event(message.from_user.id, "tx_submitted", invoice_id=data.get("invoice_id"),
                                     detail=f"conf={outcome.confirmations or '?'}")
    elif outcome.state == "underpaid":
        await state.clear()
        await record_analytics_event(message.from_user.id, "tx_underpaid", invoice_id=data.get("invoice_id"),
                                     detail=f"conf={outcome.confirmations or '?'}")
    elif outcome.state == "pending":
        await record_analytics_event(message.from_user.id, "tx_pending", invoice_id=data.get("invoice_id"))
    reply_markup = _underpaid_keyboard(int(data["invoice_id"])) if outcome.state == "underpaid" else None
    sent = await message.answer(outcome.message, reply_markup=reply_markup)
    if outcome.state in ("detected", "underpaid"):
        # پیام وضعیت را ذخیره کن تا ورکر همان پیام را زنده با شمارش تأییدها ویرایش کند.
        await _store_status_message(int(data["invoice_id"]), getattr(sent, "message_id", None))


def _underpaid_keyboard(invoice_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 بررسی مجدد وضعیت", callback_data=f"pay:{invoice_id}")],
        [InlineKeyboardButton(text="🆘 گفتگو با پشتیبانی", callback_data=f"iss:{invoice_id}")],
    ])


async def _store_status_message(invoice_id: int, message_id: int | None) -> None:
    """ذخیره‌ی شناسه پیام وضعیت روی فاکتور؛ خطای آن هرگز جریان خریدار را خراب نمی‌کند."""
    if not message_id:
        return
    try:
        async with get_session() as s:
            inv = await s.get(Invoice, invoice_id)
            if inv is not None and inv.status in ("DETECTED", "UNDERPAID"):
                inv.status_message_id = int(message_id)
                await s.commit()
    except Exception:  # noqa: BLE001 - ویرایش زنده قابلیت اضافه است، مسیر اصلی پرداخت نیست
        log.exception("could not store status message id for invoice %s", invoice_id)
