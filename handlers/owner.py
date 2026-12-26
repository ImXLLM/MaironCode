"""افزودن محصول دیجیتال از داخل بات، با دکمه‌ها و مرحله‌به‌مرحله. فقط مالک.

مراحل: نام ← قیمت ← نسخه ← توضیح ← لایسنس ← عکس ← فایل زیپ ← تأیید.
شروع با /addproduct. هر مرحله دکمه‌ی «⏭ رد کردن» یا «❌ لغو» دارد.
عکس محصول‌های قدیمی را با /setimage <شناسه> می‌توان اضافه کرد.
"""
import os
import shutil
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from backup import run_backup_once
from database import Product, get_session
import logging

from payments.catalog import add_digital_product, store_image
from payments.usdt import PaymentError

router = Router()
log = logging.getLogger("owner")

MAX_FILE_BYTES = 20 * 1024 * 1024  # سقف دانلود بات تلگرام
LICENSES = {"personal": "استفاده شخصی", "commercial": "استفاده تجاری"}
TOTAL_STEPS = 7


class AddProduct(StatesGroup):
    name = State()
    price = State()
    version = State()
    description = State()
    license = State()
    image = State()
    file = State()
    confirm = State()


class SetImage(StatesGroup):
    waiting = State()


# ---------- ابزارها ----------

def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


CANCEL = ("❌ لغو", "ap:cancel")
SKIP = ("⏭ رد کردن", "ap:skip")


def _is_owner(user_id: int | None) -> bool:
    raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return user_id is not None and raw.isdigit() and int(raw) == user_id


def _parse_price(text: str) -> str | None:
    try:
        value = Decimal(text.strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return format(value.normalize(), "f")


async def _cleanup(state: FSMContext) -> None:
    data = await state.get_data()
    tmp = data.get("tmp_dir")
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    await state.clear()


def _step(n: int, text: str) -> str:
    return f"{n}/{TOTAL_STEPS} — {text}"


def _prompt_name():
    return _step(1, "نام محصول را بنویس:"), _kb([[CANCEL]])


def _prompt_price():
    return (
        _step(2, "قیمت به USDT؟ یکی از دکمه‌ها را بزن یا عدد بنویس (مثلاً 12.5)."),
        _kb([
            [("5", "ap:price:5"), ("10", "ap:price:10"), ("25", "ap:price:25")],
            [("50", "ap:price:50"), ("100", "ap:price:100")],
            [CANCEL],
        ]),
    )


def _prompt_version():
    return _step(3, "نسخه؟ بنویس یا یکی را انتخاب کن."), _kb([[("1.0.0", "ap:ver:1.0.0"), SKIP], [CANCEL]])


def _prompt_description():
    return _step(4, "توضیح کامل محصول را بنویس (چه چیزی داخل زیپ است، چه کاری انجام می‌دهد)."), _kb([[SKIP], [CANCEL]])


def _prompt_license():
    return (
        _step(5, "نوع لایسنس؟"),
        _kb([
            [("استفاده شخصی", "ap:lic:personal"), ("استفاده تجاری", "ap:lic:commercial")],
            [SKIP],
            [CANCEL],
        ]),
    )


def _prompt_image():
    return _step(6, "عکس محصول را بفرست (یک عکس واضح)."), _kb([[SKIP], [CANCEL]])


def _prompt_file():
    return _step(7, "فایل زیپ محصول را بفرست (حداکثر ۲۰ مگابایت)."), _kb([[CANCEL]])


def _summary(data: dict) -> str:
    return (
        "📋 خلاصه‌ی محصول:\n\n"
        f"نام: {data['name']}\n"
        f"قیمت: {data['price']} USDT\n"
        f"نسخه: {data.get('version') or '—'}\n"
        f"لایسنس: {data.get('license') or '—'}\n"
        f"عکس: {'دارد ✅' if data.get('image_file_id') else 'ندارد'}\n"
        f"توضیح: {data.get('description') or '—'}\n"
        f"فایل: {data['file_name']} ({data['file_size'] // 1024} KB)\n\n"
        "ثبت شود؟"
    )


async def _show(message: Message, prompt) -> None:
    text, markup = prompt
    await message.answer(text, reply_markup=markup)


# ---------- شروع و لغو ----------

@router.message(Command("addproduct"))
async def cmd_addproduct(message: Message, state: FSMContext) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return
    await _cleanup(state)
    await state.set_state(AddProduct.name)
    await _show(message, _prompt_name())


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    if await state.get_state() is None:
        return
    await _cleanup(state)
    await message.answer("لغو شد. برای شروع دوباره: /addproduct")


@router.message(Command("setimage"))
async def cmd_setimage(message: Message, command: CommandObject, state: FSMContext) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return
    args = (command.args or "").strip()
    if not args.isdigit():
        await message.answer("فرمت: /setimage شناسه_محصول  (مثلاً /setimage 3)، بعد عکس را بفرست.")
        return
    async with get_session() as s:
        product = await s.get(Product, int(args))
    if product is None:
        await message.answer("محصولی با این شناسه پیدا نشد.")
        return
    await _cleanup(state)
    await state.update_data(setimage_product_id=product.id)
    await state.set_state(SetImage.waiting)
    await message.answer(f"عکس جدید برای «{product.name}» را بفرست. برای لغو: /cancel")


@router.message(SetImage.waiting, F.photo)
async def on_setimage_photo(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    async with get_session() as s:
        product = await s.get(Product, data["setimage_product_id"])
        if product is None:
            await message.answer("محصول پیدا نشد.")
        else:
            product.image_file_id = message.photo[-1].file_id
            try:
                product.image_path = await store_image(message.bot, product.image_file_id)
            except Exception:  # noqa: BLE001 - شناسه‌ی تلگرام کافی است؛ بک‌آپ بعداً دوباره تلاش می‌کند
                log.exception("store_image failed for product %s", product.id)
            await s.commit()
            await message.answer(f"✅ عکس «{product.name}» ذخیره شد.")
    await state.clear()


# ---------- مراحل با متن ----------

@router.message(AddProduct.name, F.text)
async def on_name(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    if not name or len(name) > 200:
        await message.answer("نام باید بین ۱ تا ۲۰۰ حرف باشد. دوباره بنویس:", reply_markup=_kb([[CANCEL]]))
        return
    await state.update_data(name=name)
    await state.set_state(AddProduct.price)
    await _show(message, _prompt_price())


@router.message(AddProduct.price, F.text)
async def on_price_text(message: Message, state: FSMContext) -> None:
    price = _parse_price(message.text)
    if price is None:
        await message.answer("قیمت معتبر نیست. یک عدد مثبت بنویس (مثلاً 12.5).", reply_markup=_prompt_price()[1])
        return
    await _set_price(message, state, price)


@router.message(AddProduct.version, F.text)
async def on_version_text(message: Message, state: FSMContext) -> None:
    await _set_version(message, state, message.text.strip()[:50] or None)


@router.message(AddProduct.description, F.text)
async def on_description_text(message: Message, state: FSMContext) -> None:
    await _set_description(message, state, message.text.strip())


@router.message(AddProduct.license, F.text)
async def on_license_text(message: Message, state: FSMContext) -> None:
    await _set_license(message, state, message.text.strip()[:500] or None)


@router.message(AddProduct.image, F.photo)
async def on_image(message: Message, state: FSMContext) -> None:
    await _set_image(message, state, message.photo[-1].file_id)


@router.message(AddProduct.image, F.text)
async def on_image_text(message: Message, state: FSMContext) -> None:
    await message.answer("عکس بفرست، یا «⏭ رد کردن» را بزن.", reply_markup=_prompt_image()[1])


@router.message(AddProduct.file)
async def on_file_wrong(message: Message, state: FSMContext) -> None:
    if message.document is None:
        await message.answer("فایل زیپ را بفرست، نه متن یا عکس.", reply_markup=_prompt_file()[1])


# ---------- فایل ----------

@router.message(AddProduct.file, F.document)
async def on_file(message: Message, state: FSMContext) -> None:
    doc = message.document
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        await message.answer("فایل بزرگ‌تر از ۲۰ مگابایت است. فایل کوچک‌تر بفرست.", reply_markup=_prompt_file()[1])
        return

    await _cleanup_tmp_only(state)
    tmp = tempfile.mkdtemp(prefix="addproduct_")
    file_name = doc.file_name or "product.zip"
    local = Path(tmp) / file_name
    await message.bot.download(doc, destination=local)

    await state.update_data(tmp_dir=tmp, file_path=str(local), file_name=file_name,
                            file_size=local.stat().st_size if local.exists() else (doc.file_size or 0))
    await state.set_state(AddProduct.confirm)
    data = await state.get_data()
    await message.answer(_summary(data), reply_markup=_kb([[("✅ ثبت محصول", "ap:confirm")], [CANCEL]]))


async def _cleanup_tmp_only(state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("tmp_dir"):
        shutil.rmtree(data["tmp_dir"], ignore_errors=True)


# ---------- انتقال بین مراحل ----------

async def _set_price(message: Message, state: FSMContext, price: str) -> None:
    await state.update_data(price=price)
    await state.set_state(AddProduct.version)
    await _show(message, _prompt_version())


async def _set_version(message: Message, state: FSMContext, version: str | None) -> None:
    await state.update_data(version=version)
    await state.set_state(AddProduct.description)
    await _show(message, _prompt_description())


async def _set_description(message: Message, state: FSMContext, description: str | None) -> None:
    await state.update_data(description=description or "")
    await state.set_state(AddProduct.license)
    await _show(message, _prompt_license())


async def _set_license(message: Message, state: FSMContext, license_text: str | None) -> None:
    await state.update_data(license=license_text)
    await state.set_state(AddProduct.image)
    await _show(message, _prompt_image())


async def _set_image(message: Message, state: FSMContext, file_id: str | None) -> None:
    await state.update_data(image_file_id=file_id)
    await state.set_state(AddProduct.file)
    await _show(message, _prompt_file())


@router.callback_query(F.data.startswith("ap:"))
async def on_callback(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_owner(cb.from_user.id if cb.from_user else None):
        await cb.answer("فقط برای مالک", show_alert=True)
        return

    current = await state.get_state()
    action = cb.data.split(":", 2)
    msg = cb.message
    await cb.answer()

    if action[1] == "cancel":
        await _cleanup(state)
        await msg.answer("لغو شد. برای شروع دوباره: /addproduct")
        return

    if action[1] == "confirm":
        if current != AddProduct.confirm.state:
            await msg.answer("این مرحله دیگر فعال نیست.")
            return
        await _confirm(msg, state)
        return

    if current is None:
        await msg.answer("برای شروع: /addproduct")
        return

    if action[1] == "price" and current == AddProduct.price.state:
        await _set_price(msg, state, action[2])
    elif action[1] == "ver" and current == AddProduct.version.state:
        await _set_version(msg, state, action[2])
    elif action[1] == "lic" and current == AddProduct.license.state:
        await _set_license(msg, state, LICENSES.get(action[2]))
    elif action[1] == "skip":
        if current == AddProduct.version.state:
            await _set_version(msg, state, None)
        elif current == AddProduct.description.state:
            await _set_description(msg, state, None)
        elif current == AddProduct.license.state:
            await _set_license(msg, state, None)
        elif current == AddProduct.image.state:
            await _set_image(msg, state, None)
        else:
            await msg.answer("این مرحله رد کردن ندارد.")
    else:
        await msg.answer("این دکمه دیگر فعال نیست. از همان مرحله ادامه بده.")


async def _confirm(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    image_path = None
    if data.get("image_file_id"):
        try:
            image_path = await store_image(message.bot, data["image_file_id"])
        except Exception:  # noqa: BLE001
            log.exception("store_image failed during product creation")
    try:
        product = await add_digital_product(
            name=data["name"],
            price_usdt=data["price"],
            file_path=data["file_path"],
            description=data.get("description") or "",
            version=data.get("version"),
            license_text=data.get("license"),
            image_file_id=data.get("image_file_id"),
            image_path=image_path,
        )
    except PaymentError as exc:
        await message.answer(f"⚠️ ثبت نشد: {exc}\nاز /addproduct دوباره شروع کن.")
        await _cleanup(state)
        return

    await _cleanup(state)
    await message.answer(
        f"✅ محصول ثبت شد.\nشناسه: {product.id}\nخریداران با /buy {product.id} می‌خرند."
    )


@router.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return
    await message.answer("⏳ در حال ساخت بک‌آپ...")
    try:
        result = await run_backup_once(message.bot, message.from_user.id)
    except Exception as exc:  # noqa: BLE001
        await message.answer(f"⚠️ بک‌آپ ناموفق بود: {exc}")
        return
    await message.answer(f"✅ بک‌آپ فرستاده شد ({result['parts']} فایل).")
