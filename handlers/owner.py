"""مدیریت فروشگاه از داخل بات (فقط مالک).

افزودن محصول با فرم دکمه‌ای: نام ← قیمت ← نسخه ← توضیح ← لایسنس ← عکس(ها) ← فایل زیپ ← خلاصه.
در خلاصه می‌توان هر فیلد را ویرایش کرد، دسته و برچسب انتخاب کرد، پیش‌نمایش دید،
و به‌صورت پیش‌نویس یا منتشرشده ثبت کرد.
فهرست /products: نمایش/پنهان، قیمت، تخفیف، توضیح، برچسب، عکس، کپی و حذف.
"""
import asyncio
import logging
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from backup import run_backup_once
from broadcasting import audience_user_ids, create_campaign
from database import Category, OrderItem, Product, ProductImage, ProductRelation, get_session
from handlers.card import format_card, product_fields
from handlers.owner_ui import (  # noqa: F401 - بازصادرات برای سازگاری
    CANCEL,
    LICENSES,
    MAX_DESCRIPTION,
    MAX_FILE_BYTES,
    SKIP,
    STEP_PREFIX,
    TOTAL_STEPS,
    _kb,
    _parse_price,
    _prompt_description,
    _prompt_file,
    _prompt_image,
    _prompt_license,
    _prompt_name,
    _prompt_price,
    _prompt_tags,
    _prompt_version,
    _step,
    _summary,
    _summary_kb,
)
from payments.catalog import ImageError, add_digital_product, store_image
from payments.models import Invoice
from payments.usdt import PaymentError, usdt_to_micro

router = Router()
log = logging.getLogger("owner")



class AddProduct(StatesGroup):
    name = State()
    price = State()
    version = State()
    description = State()
    license = State()
    image = State()
    tags = State()
    new_category = State()
    file = State()
    confirm = State()


class EditValue(StatesGroup):
    waiting = State()


class SetImage(StatesGroup):
    waiting = State()


# ---------- ابزارها ----------





def _is_owner(user_id: int | None) -> bool:
    raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return user_id is not None and raw.isdigit() and int(raw) == user_id


is_owner = _is_owner  # نام عمومی برای کیبوردها و منو


async def _deny_if_not_owner(message: Message) -> bool:
    """گارد قدم‌های فرم مالک (دفاع در عمق، فاز ۹): ورودی‌ها هم گارد دارند، ولی
    قدم‌های FSM نباید فقط به «غیرممکن‌بودن رسیدن» تکیه کنند. True یعنی رد شد."""
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return True
    return False




async def _cleanup(state: FSMContext) -> None:
    data = await state.get_data()
    tmp = data.get("tmp_dir")
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    await state.clear()


async def _cleanup_tmp_only(state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("tmp_dir"):
        shutil.rmtree(data["tmp_dir"], ignore_errors=True)
        await state.update_data(tmp_dir=None)




# ---------- متن و دکمه‌ی هر مرحله ----------





















async def _show(message: Message, state: FSMContext, prompt) -> None:
    """پیام مرحله را نشان می‌دهد؛ در حالت ویرایش، شماره‌ی مرحله حذف می‌شود."""
    text, markup = prompt
    if (await state.get_data()).get("editing"):
        text = STEP_PREFIX.sub("", text)
    await message.answer(text, reply_markup=markup)


async def _send_summary(message: Message, state: FSMContext) -> None:
    await state.set_state(AddProduct.confirm)
    await message.answer(_summary(await state.get_data()), reply_markup=_summary_kb())


async def _advance(message: Message, state: FSMContext, next_state: State, prompt) -> None:
    """به مرحله‌ی بعد می‌رود؛ اگر در حالت ویرایش از خلاصه باشیم، به خلاصه برمی‌گردد."""
    if (await state.get_data()).get("editing"):
        await state.update_data(editing=False)
        await _send_summary(message, state)
        return
    await state.set_state(next_state)
    await _show(message, state, prompt)


async def _back_to_summary(message: Message, state: FSMContext) -> None:
    await state.update_data(editing=False)
    await _send_summary(message, state)


# ---------- شروع، لغو، و /setimage ----------

@router.message(Command("addproduct"))
async def cmd_addproduct(message: Message, state: FSMContext) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return
    await _cleanup(state)
    await state.set_state(AddProduct.name)
    await _show(message, state, _prompt_name())


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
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
    if await _deny_if_not_owner(message):
        return
    data = await state.get_data()
    async with get_session() as s:
        product = await s.get(Product, data["setimage_product_id"])
        if product is None:
            await message.answer("محصول پیدا نشد.")
        else:
            file_id = message.photo[-1].file_id
            try:
                product.image_path = await store_image(message.bot, file_id)
            except ImageError as exc:
                await message.answer(f"⚠️ این عکس قبول نشد: {exc}")
                await state.clear()
                return
            except Exception:
                log.exception("store_image failed for product %s", product.id)
                product.image_path = None
            product.image_file_id = file_id
            await s.commit()
            await message.answer(f"✅ عکس «{product.name}» ذخیره شد.")
    await state.clear()


# ---------- مراحل با متن ----------

@router.message(AddProduct.name, F.text)
async def on_name(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    name = message.text.strip()
    if not name or len(name) > 200:
        await message.answer("نام باید بین ۱ تا ۲۰۰ حرف باشد. دوباره بنویس:", reply_markup=_kb([[CANCEL]]))
        return
    await state.update_data(name=name)
    await _advance(message, state, AddProduct.price, _prompt_price())


@router.message(AddProduct.price, F.text)
async def on_price_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    price = _parse_price(message.text)
    if price is None:
        await message.answer("قیمت معتبر نیست. یک عدد مثبت بنویس (مثلاً 12.5).", reply_markup=_prompt_price()[1])
        return
    await _set_price(message, state, price)


@router.message(AddProduct.version, F.text)
async def on_version_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    await _set_version(message, state, message.text.strip()[:50] or None)


@router.message(AddProduct.description, F.text)
async def on_description_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    await _set_description(message, state, message.text.strip()[:MAX_DESCRIPTION])


@router.message(AddProduct.license, F.text)
async def on_license_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    await _set_license(message, state, message.text.strip()[:500] or None)


@router.message(AddProduct.image, F.photo)
async def on_image(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    data = await state.get_data()
    file_id = message.photo[-1].file_id
    # اول عکس را بررسی و استاندارد می‌کنیم؛ عکس نامناسب ذخیره نمی‌شود
    try:
        path = await store_image(message.bot, file_id)
    except ImageError as exc:
        await message.answer(f"⚠️ این عکس قبول نشد: {exc}\nعکس دیگری بفرست.", reply_markup=_prompt_image()[1])
        return
    except Exception:
        log.exception("image download failed; keeping telegram file_id only")
        path = None

    if data.get("editing"):  # جایگزینی کاور؛ گالری قبلی پاک می‌شود
        await state.update_data(image_file_id=file_id, image_path=path, extra_file_ids=[], extra_paths=[])
        await _back_to_summary(message, state)
        return
    if not data.get("image_file_id"):
        await state.update_data(image_file_id=file_id, image_path=path)
        message_text = "✅ کاور ذخیره شد. عکس‌های بیشتر را بفرست یا ✅ تمام را بزن."
    else:
        extras = (data.get("extra_file_ids") or []) + [file_id]
        extra_paths = (data.get("extra_paths") or []) + [path]
        await state.update_data(extra_file_ids=extras, extra_paths=extra_paths)
        message_text = f"✅ عکس اضافه شد ({len(extras)} عکس گالری). بیشتر بفرست یا ✅ تمام را بزن."
    await message.answer(message_text, reply_markup=_prompt_image()[1])


@router.message(AddProduct.image, F.text)
async def on_image_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    await message.answer("عکس بفرست، یا «✅ تمام» / «⏭ رد کردن» را بزن.", reply_markup=_prompt_image()[1])


@router.message(AddProduct.tags, F.text)
async def on_tags_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    value = message.text.strip()
    tags = None if value in ("-", "") else value[:500]
    await state.update_data(tags=tags)
    await _back_to_summary(message, state)


@router.message(AddProduct.new_category, F.text)
async def on_new_category_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    name = message.text.strip()[:100]
    if not name:
        await message.answer("نام دسته خالی است. دوباره بنویس:", reply_markup=_kb([[CANCEL]]))
        return
    async with get_session() as s:
        cat = (await s.execute(select(Category).where(Category.name == name))).scalars().first()
        if cat is None:
            cat = Category(name=name)
            s.add(cat)
            await s.flush()
        cat_id = cat.id
        await s.commit()
    await state.update_data(category_id=cat_id, category_name=name)
    await _back_to_summary(message, state)


# ---------- فایل زیپ ----------

@router.message(AddProduct.file, F.document)
async def on_file(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    doc = message.document
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        await message.answer("فایل بزرگ‌تر از ۲۰ مگابایت است. فایل کوچک‌تر بفرست.", reply_markup=_prompt_file()[1])
        return

    await _cleanup_tmp_only(state)
    tmp = tempfile.mkdtemp(prefix="addproduct_")
    # فقط نام پایه‌ی فایل: نام ارسالی تلگرام نباید مسیر بسازد (مثل ../)
    file_name = Path(doc.file_name or "product.zip").name or "product.zip"
    local = Path(tmp) / file_name
    await message.bot.download(doc, destination=local)

    # بررسی زیپ: باید باز شود و خراب نباشد
    try:
        entries = await asyncio.to_thread(_check_zip, local)  # خواندن کامل زیپ روی thread، نه event loop
    except ValueError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        await message.answer(f"⚠️ {exc}. یک فایل زیپ سالم بفرست.", reply_markup=_prompt_file()[1])
        return

    await state.update_data(
        tmp_dir=tmp, file_path=str(local), file_name=file_name,
        file_size=local.stat().st_size, zip_entries=entries,
    )
    await _send_summary(message, state)


def _check_zip(path: Path) -> int:
    """زیپ باید باز شود و خراب نباشد؛ تعداد فایل‌ها را برمی‌گرداند."""
    if not zipfile.is_zipfile(path):
        raise ValueError("فایل زیپ معتبر نیست")
    with zipfile.ZipFile(path) as zf:
        if zf.testzip() is not None:
            raise ValueError("فایل زیپ خراب است")
        return len(zf.namelist())


@router.message(AddProduct.file)
async def on_file_wrong(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    if message.document is None:
        await message.answer("فایل زیپ را بفرست، نه متن یا عکس.", reply_markup=_prompt_file()[1])


# ---------- ورودی‌های مرحله‌ها (مشترک بین فرم و خلاصه) ----------

async def _set_price(message: Message, state: FSMContext, price: str) -> None:
    await state.update_data(price=price)
    await _advance(message, state, AddProduct.version, _prompt_version())


async def _set_version(message: Message, state: FSMContext, version: str | None) -> None:
    await state.update_data(version=version)
    await _advance(message, state, AddProduct.description, _prompt_description())


async def _set_description(message: Message, state: FSMContext, description: str | None) -> None:
    await state.update_data(description=description or "")
    await _advance(message, state, AddProduct.license, _prompt_license())


async def _set_license(message: Message, state: FSMContext, license_text: str | None) -> None:
    await state.update_data(license=license_text)
    await _advance(message, state, AddProduct.image, _prompt_image())


EDIT_TARGETS = {
    "name": (AddProduct.name, _prompt_name),
    "price": (AddProduct.price, _prompt_price),
    "version": (AddProduct.version, _prompt_version),
    "description": (AddProduct.description, _prompt_description),
    "license": (AddProduct.license, _prompt_license),
    "image": (AddProduct.image, _prompt_image),
    "tags": (AddProduct.tags, _prompt_tags),
}


async def _preview(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    text = format_card({
        "name": data["name"],
        "price_text": data["price"],
        "version": data.get("version"),
        "license": data.get("license"),
        "description": data.get("description"),
        "category": data.get("category_name"),
        "tags": data.get("tags"),
    })
    if data.get("image_file_id"):
        await message.answer_photo(photo=data["image_file_id"], caption=text[:1024])
    else:
        await message.answer(text)


# ---------- دکمه‌های فرم و خلاصه ----------

@router.callback_query(F.data.startswith("ap:"))
async def on_callback(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_owner(cb.from_user.id if cb.from_user else None):
        await cb.answer("فقط برای مالک", show_alert=True)
        return

    current = await state.get_state()
    parts = cb.data.split(":")
    action = parts[1]
    args = parts[2:]
    msg = cb.message
    await cb.answer()

    if action == "cancel":
        await _cleanup(state)
        await msg.answer("لغو شد. برای شروع دوباره: /addproduct")
        return

    if current is None:
        await msg.answer("برای شروع: /addproduct")
        return

    in_summary = current == AddProduct.confirm.state

    if action == "confirm":
        if not in_summary:
            await msg.answer("این مرحله دیگر فعال نیست.")
            return
        active = not (args and args[0] == "draft")
        await _confirm(msg, state, active=active)
        return

    if action == "edit":
        target = EDIT_TARGETS.get(args[0]) if args else None
        if not in_summary or target is None:
            await msg.answer("این دکمه دیگر فعال نیست.")
            return
        next_state, prompt = target
        await state.update_data(editing=True)
        await state.set_state(next_state)
        await _show(msg, state, prompt())
        return

    if action == "preview":
        if not in_summary:
            await msg.answer("این دکمه دیگر فعال نیست.")
            return
        await _preview(msg, state)
        return

    if action == "cat":
        if not in_summary:
            await msg.answer("این دکمه دیگر فعال نیست.")
            return
        async with get_session() as s:
            cats = (await s.execute(select(Category).order_by(Category.name))).scalars().all()
        rows = [[(c.name, f"ap:catset:{c.id}")] for c in cats]
        rows += [[("➕ دسته‌ی جدید", "ap:catnew")], [("بدون دسته", "ap:catnone")], [("⬅️ برگشت", "ap:back")]]
        await msg.answer("🗂 دسته را انتخاب کن:", reply_markup=_kb(rows))
        return

    if action == "catset" and in_summary:
        try:
            cat_id = int(args[0])
        except (ValueError, IndexError):
            await msg.answer("دسته‌ی نامعتبر است.")
            return
        async with get_session() as s:
            cat = await s.get(Category, cat_id)
        if cat is None:
            await msg.answer("این دسته پیدا نشد.")
            return
        await state.update_data(category_id=cat.id, category_name=cat.name)
        await _send_summary(msg, state)
        return

    if action == "catnone" and in_summary:
        await state.update_data(category_id=None, category_name=None)
        await _send_summary(msg, state)
        return

    if action == "catnew" and in_summary:
        await state.set_state(AddProduct.new_category)
        await msg.answer("اسم دسته‌ی جدید را بنویس:", reply_markup=_kb([[CANCEL]]))
        return

    if action == "back" and in_summary:
        await _send_summary(msg, state)
        return

    if action == "imgdone" and current == AddProduct.image.state:
        if not (await state.get_data()).get("image_file_id"):
            await msg.answer("اول حداقل یک عکس بفرست. عکس اجباری است.", reply_markup=_prompt_image()[1])
            return
        await _advance(msg, state, AddProduct.file, _prompt_file())
        return

    if action == "price" and current == AddProduct.price.state:
        await _set_price(msg, state, args[0])
    elif action == "ver" and current == AddProduct.version.state:
        await _set_version(msg, state, args[0])
    elif action == "lic" and current == AddProduct.license.state:
        await _set_license(msg, state, LICENSES.get(args[0]))
    elif action == "skip":
        if current == AddProduct.version.state:
            await _set_version(msg, state, None)
        elif current == AddProduct.license.state:
            await _set_license(msg, state, None)
        elif current == AddProduct.tags.state:
            await state.update_data(tags=None)
            await _back_to_summary(msg, state)
        else:
            await msg.answer("این مرحله رد کردن ندارد.")
    else:
        await msg.answer("این دکمه دیگر فعال نیست. از همان مرحله ادامه بده.")


def missing_required(data: dict) -> list[str]:
    """فیلدهای اجباری که خالی‌اند. محصول بدون عکس یا توضیح ذخیره نمی‌شود."""
    missing = []
    if not (data.get("description") or "").strip():
        missing.append("توضیح")
    if not data.get("image_file_id"):
        missing.append("عکس")
    return missing


async def _confirm(message: Message, state: FSMContext, active: bool) -> None:
    data = await state.get_data()
    missing = missing_required(data)
    if missing:
        await message.answer(
            f"⚠️ ثبت نشد. فیلد اجباری خالی است: {'، '.join(missing)}.\n"
            "از دکمه‌ی ✏️ همان فیلد را پر کن.",
            reply_markup=_summary_kb(),
        )
        return
    cover = data.get("image_file_id")
    image_path = data.get("image_path")
    if cover and not image_path:  # برای مسیرهای قدیمی که عکس قبلاً ذخیره نشده
        try:
            image_path = await store_image(message.bot, cover)
        except Exception:
            log.exception("store_image failed during product creation")
            image_path = None
    try:
        product = await add_digital_product(
            name=data["name"],
            price_usdt=data["price"],
            file_path=data["file_path"],
            description=data.get("description") or "",
            version=data.get("version"),
            license_text=data.get("license"),
            image_file_id=cover,
            image_path=image_path,
            tags=data.get("tags"),
            category_id=data.get("category_id"),
            active=active,
        )
    except PaymentError as exc:
        await message.answer(f"⚠️ ثبت نشد: {exc}\nاز /addproduct دوباره شروع کن.")
        await _cleanup(state)
        return

    extras = data.get("extra_file_ids") or []
    extra_paths = data.get("extra_paths") or []
    if extras:
        async with get_session() as s:
            for pos, file_id in enumerate(extras, start=1):
                path = extra_paths[pos - 1] if pos - 1 < len(extra_paths) else None
                s.add(ProductImage(product_id=product.id, image_file_id=file_id, image_path=path, position=pos))
            await s.commit()

    await _cleanup(state)
    status = "منتشر شد ✅" if active else "به‌صورت پیش‌نویس ذخیره شد 📝 (با /products منتشرش کن)"
    await message.answer(
        f"محصول {status}\nشناسه: {product.id}\nخریداران با دکمه‌ی «🛒 خرید با USDT» زیر کارت محصول می‌خرند."
    )


# ---------- /products: مدیریت محصول‌های ثبت‌شده ----------

def _manage_kb(pid: int) -> InlineKeyboardMarkup:
    return _kb([
        [("👁 نمایش/پنهان", f"pm:{pid}:toggle"), ("💰 قیمت", f"pm:{pid}:price")],
        [("🏷 تخفیف", f"pm:{pid}:sale"), ("📝 توضیح", f"pm:{pid}:desc")],
        [("🔖 برچسب", f"pm:{pid}:tags"), ("🖼 عکس", f"pm:{pid}:image")],
        [("🔗 مکمل‌ها", f"pm:{pid}:related"), ("📋 کپی", f"pm:{pid}:copy")],
        [("🆕 اطلاع آپدیت نسخه", f"pm:{pid}:vupdate")],
        [("🗑 حذف", f"pm:{pid}:del")],
    ])


@router.message(Command("products"))
async def cmd_products(message: Message) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return
    async with get_session() as s:
        rows = (await s.execute(
            select(Product).options(selectinload(Product.category))
            .where(Product.product_type == "digital").order_by(Product.id).limit(30)
        )).scalars().all()
    if not rows:
        await message.answer("هنوز محصولی ثبت نشده. با /addproduct شروع کن.")
        return
    for p in rows:
        status = "🟢 منتشر" if p.active else "⚪ پیش‌نویس/پنهان"
        text = f"{status}\n\n" + format_card(product_fields(p, p.category.name if p.category else None))
        await message.answer(text[:4000], reply_markup=_manage_kb(p.id))


PROMPTS_BY_FIELD = {
    "price": "قیمت جدید به USDT را بنویس (مثلاً 12.5):",
    "sale": "قیمت تخفیفی به USDT را بنویس. برای حذف تخفیف، 0 بنویس:",
    "desc": "توضیح جدید را بنویس:",
    "tags": "برچسب‌ها را با کاما بنویس (برای پاک کردن، - بنویس):",
    "image": "عکس جدید را بفرست:",
}


@router.callback_query(F.data.startswith("pm:"))
async def on_manage(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_owner(cb.from_user.id if cb.from_user else None):
        await cb.answer("فقط برای مالک", show_alert=True)
        return
    try:
        _, raw_id, action = cb.data.split(":", 2)
        pid = int(raw_id)
    except ValueError:
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    await cb.answer()
    msg = cb.message

    async with get_session() as s:
        product = await s.get(Product, pid)
        if product is None:
            await msg.answer("این محصول دیگر وجود ندارد.")
            return

        if action == "related":
            text, kb = await _related_view(pid)
            await msg.answer(text, reply_markup=kb)
            return

        if action == "vupdate":
            recipients = await audience_user_ids("buyers", product_id=pid)
            ver = f" (نسخه {product.version})" if product.version else ""
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"✅ ارسال برای {len(recipients)} خریدار گذشته",
                                      callback_data=f"vu:confirm:{pid}")],
                [InlineKeyboardButton(text="❌ لغو", callback_data=f"vu:cancel:{pid}")],
            ])
            await msg.answer(
                f"🆕 اطلاع‌رسانی آپدیت نسخه{ver} محصول «{product.name}»\n\n"
                f"خریداران گذشته: {len(recipients)} نفر\n"
                "پیام می‌گوید از «📥 خریدهای من» فایل تازه را رایگان دوباره دانلود کنند.\n"
                "ارسال کنم؟", reply_markup=kb)
            return

        if action == "toggle":
            product.active = not product.active
            await s.commit()
            await msg.answer(f"{'🟢 منتشر شد' if product.active else '⚪ پنهان/پیش‌نویس شد'}: {product.name}")
            return

        if action == "copy":
            dup = Product(
                name=f"{product.name} (کپی)"[:200], description=product.description,
                price=product.price, currency=product.currency, stock=product.stock,
                category_id=product.category_id, active=False, product_type=product.product_type,
                price_usdt_micro=product.price_usdt_micro,
                sale_price_usdt_micro=product.sale_price_usdt_micro,
                file_path=product.file_path, r2_key=product.r2_key, file_size=product.file_size,
                version=product.version, license_text=product.license_text,
                image_file_id=product.image_file_id, image_path=product.image_path, tags=product.tags,
            )
            s.add(dup)
            await s.flush()
            gallery = (await s.execute(
                select(ProductImage).where(ProductImage.product_id == product.id)
            )).scalars().all()
            for img in gallery:
                s.add(ProductImage(product_id=dup.id, image_file_id=img.image_file_id,
                                   image_path=img.image_path, position=img.position))
            await s.commit()
            await msg.answer(f"📋 کپی ساخته شد (پیش‌نویس): شناسه {dup.id}. با /products منتشرش کن.")
            return

        if action == "del":
            used = (await s.execute(select(Invoice.id).where(Invoice.product_id == pid).limit(1))).first() \
                or (await s.execute(select(OrderItem.id).where(OrderItem.product_id == pid).limit(1))).first()
            if used:
                product.active = False
                await s.commit()
                await msg.answer("این محصول صورتحساب یا سفارش دارد، پس حذف نشد و پنهان شد.")
                return
            for img in (await s.execute(
                select(ProductImage).where(ProductImage.product_id == pid)
            )).scalars().all():
                await s.delete(img)
            await s.delete(product)
            await s.commit()
            await msg.answer(f"🗑 محصول «{product.name}» حذف شد. فایل‌های زیپ و عکس‌ها نگه داشته شدند.")
            return

    if action in PROMPTS_BY_FIELD:
        await state.set_state(EditValue.waiting)
        await state.update_data(edit_pid=pid, edit_field=action)
        await msg.answer(PROMPTS_BY_FIELD[action] + "\n(برای لغو: /cancel)")
        return

    await msg.answer("این دکمه دیگر فعال نیست.")


@router.message(EditValue.waiting, F.text)
async def on_edit_text(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    data = await state.get_data()
    field = data["edit_field"]
    value = message.text.strip()
    if field == "image":
        await message.answer("عکس بفرست، نه متن. برای لغو: /cancel")
        return

    async with get_session() as s:
        product = await s.get(Product, data["edit_pid"])
        if product is None:
            await state.clear()
            await message.answer("این محصول دیگر وجود ندارد.")
            return
        try:
            if field == "price":
                micro = usdt_to_micro(value)
                product.price_usdt_micro = micro
                product.price = micro / 1_000_000
            elif field == "sale":
                if value in ("0", "-", ""):
                    product.sale_price_usdt_micro = None
                else:
                    product.sale_price_usdt_micro = usdt_to_micro(value)
            elif field == "desc":
                product.description = value[:MAX_DESCRIPTION]
            elif field == "tags":
                product.tags = None if value in ("-", "") else value[:500]
        except PaymentError as exc:
            await message.answer(f"⚠️ {exc}. دوباره بنویس یا /cancel.")
            return
        await s.commit()
        name = product.name
    await state.clear()
    await message.answer(f"✅ «{name}» به‌روز شد.")


@router.message(EditValue.waiting, F.photo)
async def on_edit_photo(message: Message, state: FSMContext) -> None:
    if await _deny_if_not_owner(message):
        return
    data = await state.get_data()
    if data.get("edit_field") != "image":
        await message.answer("برای این فیلد متن بفرست، نه عکس.")
        return
    file_id = message.photo[-1].file_id
    try:
        path = await store_image(message.bot, file_id)
    except ImageError as exc:
        await message.answer(f"⚠️ این عکس قبول نشد: {exc}")
        return
    except Exception:
        log.exception("store_image failed in /products")
        path = None
    async with get_session() as s:
        product = await s.get(Product, data["edit_pid"])
        if product is None:
            await message.answer("این محصول دیگر وجود ندارد.")
        else:
            product.image_file_id = file_id
            product.image_path = path
            await s.commit()
            await message.answer(f"✅ عکس «{product.name}» به‌روز شد.")
    await state.clear()


# ---------- بک‌آپ دستی ----------

@router.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await message.answer("این فرمان فقط برای مالک فروشگاه است.")
        return
    await message.answer("⏳ در حال ساخت بک‌آپ...")
    try:
        result = await run_backup_once(message.bot, message.from_user.id)
    except Exception as exc:  # noqa: BLE001 - خطای بک‌آپ باید به مالک نشان داده شود
        await message.answer(f"⚠️ بک‌آپ ناموفق بود: {exc}")
        return
    await message.answer(f"✅ بک‌آپ فرستاده شد ({result['parts']} فایل).")


# ---------- محصولات مرتبط (مکمل) در مدیریت محصول مالک ----------

async def _related_view(pid: int) -> tuple[str, InlineKeyboardMarkup]:
    async with get_session() as s:
        product = await s.get(Product, pid)
        stmt = (
            select(Product)
            .join(ProductRelation, ProductRelation.related_product_id == Product.id)
            .where(ProductRelation.product_id == pid)
            .order_by(ProductRelation.sort_order, Product.id)
        )
        rows = list((await s.execute(stmt)).scalars().all())
        plan = [(p.id, p.name) for p in rows]
        pname = product.name if product else "محصول"
    lines = [f"🔗 مکمل‌های «{pname}»:\n"]
    kb_rows = []
    if not plan:
        lines.append("هنوز مکملی وصل نشده است. روی کارت محصول دکمه «محصولات مرتبط» فقط با مکمل فعال دیده می‌شود.")
    for rid, rname in plan:
        lines.append(f"• {rname}")
        kb_rows.append([InlineKeyboardButton(text=f"❌ حذف: {rname[:32]}", callback_data=f"relm:rm:{pid}:{rid}")])
    kb_rows.append([InlineKeyboardButton(text="➕ افزودن مکمل", callback_data=f"relm:add:{pid}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


async def _related_picker(pid: int) -> tuple[str, InlineKeyboardMarkup]:
    async with get_session() as s:
        related_ids = set((await s.execute(
            select(ProductRelation.related_product_id)
            .where(ProductRelation.product_id == pid))).scalars().all())
        rows = list((await s.execute(
            select(Product).where(
                Product.id != pid, Product.product_type == "digital")
            .order_by(Product.id).limit(40)))).scalars().all()
        plan = [(p.id, p.name, p.id in related_ids) for p in rows]
    lines = ["➕ یک محصول را برای وصل‌کردن به‌عنوان مکمل انتخاب کنید:"]
    kb_rows = []
    for rid, rname, already in plan[:20]:
        if already:
            continue
        kb_rows.append([InlineKeyboardButton(text=f"➕ {rname[:36]}", callback_data=f"relm:addone:{pid}:{rid}")])
    kb_rows.append([InlineKeyboardButton(text="⬅️ بازگشت", callback_data=f"relm:view:{pid}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


@router.callback_query(F.data.startswith("relm:"))
async def on_related_admin(cb: CallbackQuery) -> None:
    if not _is_owner(cb.from_user.id if cb.from_user else None):
        await cb.answer("فقط برای مالک", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    if len(parts) < 3 or not parts[2].isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    action, pid = parts[1], int(parts[2])
    await cb.answer()
    if action == "view":
        text, kb = await _related_view(pid)
    elif action == "add":
        text, kb = await _related_picker(pid)
    elif action in ("addone", "rm") and len(parts) == 4 and parts[3].isdigit():
        rid = int(parts[3])
        if rid == pid:
            await cb.answer("محصول نمی‌تواند مکمل خودش باشد.", show_alert=True)
            return
        async with get_session() as s:
            if action == "addone":
                exists = (await s.execute(
                    select(ProductRelation.product_id).where(
                        ProductRelation.product_id == pid,
                        ProductRelation.related_product_id == rid).limit(1))).first()
                if exists is None:
                    s.add(ProductRelation(product_id=pid, related_product_id=rid, sort_order=0))
            else:
                rel = await s.get(ProductRelation, (pid, rid))
                if rel is not None:
                    await s.delete(rel)
            await s.commit()
        text, kb = await _related_view(pid)
    else:
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:  # noqa: BLE001
        await cb.message.answer(text, reply_markup=kb)


# ---------- اطلاع‌رسانی آپدیت نسخه به خریداران گذشته (فاز C) ----------

@router.callback_query(F.data.startswith("vu:"))
async def on_version_update(cb: CallbackQuery) -> None:
    if not _is_owner(cb.from_user.id if cb.from_user else None):
        await cb.answer("فقط برای مالک", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("confirm", "cancel") or not parts[2].isdigit():
        await cb.answer("درخواست نامعتبر است.", show_alert=True)
        return
    action, pid = parts[1], int(parts[2])
    await cb.answer()
    if action == "cancel":
        try:
            await cb.message.edit_text("اطلاع‌رسانی آپدیت لغو شد.")
        except Exception:  # noqa: BLE001
            await cb.message.answer("اطلاع‌رسانی آپدیت لغو شد.")
        return
    async with get_session() as s:
        product = await s.get(Product, pid)
        pname = product.name if product else None
        ver = (product.version or "") if product else ""
    if product is None:
        await cb.answer("این محصول دیگر وجود ندارد.", show_alert=True)
        return
    ver_part = f" (نسخه {ver})" if ver else ""
    text = (f"🆕 نسخه تازه‌ی «{pname}»{ver_part} منتشر شد.\n\n"
            "برای دانلود دوباره‌ی رایگان فایل تازه، از منوی «📥 خریدهای من» همین محصول را انتخاب کنید.")
    camp = await create_campaign(text, "buyers", created_by=int(cb.from_user.id or 0),
                                 kind="version_update", product_id=pid)
    msg = f"✅ در صف ارسال گذاشته شد؛ {camp.total_count} خریدار گذشته این آپدیت را دریافت می‌کنند."
    try:
        await cb.message.edit_text(msg)
    except Exception:  # noqa: BLE001
        await cb.message.answer(msg)
