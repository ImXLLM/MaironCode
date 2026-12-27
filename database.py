"""مدیریت دیتابیس SQLite برای فروشگاه آنلاین.

استفاده از SQLAlchemy (async) برای ذخیره‌سازی دائمی:
- محصولات، دسته‌بندی‌ها، سفارشات و جزئیات سفارش.

برای اجرا: ابتدا `init_db()` را فراخوانی کن (یا از `create_tables()` استفاده کن).
سپس برایتهر끈 از `get_session()` برای دسترسی به دیتابیس استفاده کن.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    inspect,
    text,
)
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, relationship

# مسیر دیتابیس: در همان مسیر پروژه (و در Railway/Render قابل تغییر با متغیر DB_URL)
DB_PATH = os.getenv("DB_PATH", os.path.join(os.path.dirname(__file__), "shop.db"))
_url = os.getenv("DATABASE_URL", f"sqlite+aiosqlite:///{DB_PATH}")

# اگر آدرس PostgreSQL به صورت postgresql:// اومده باشد (مثل those در Railway)،
# آن را به postgresql+asyncpg:// تبدیل می‌کنیم تا SQLAlchemy از موتور asyncpg استفاده کند
# و نیازی به نصب psycopg نباشد.
if _url.startswith("postgresql://"):
    _url = _url.replace("postgresql://", "postgresql+asyncpg://", 1)

DATABASE_URL = _url

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# جدول‌ها
# ---------------------------------------------------------------------------

class Category(Base):
    __tablename__ = "categories"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    name: str = Column(String(100), nullable=False, unique=True)
    description: str | None = Column(Text, nullable=True)
    # مسطح می‌ماند (زیردسته در تلگرام سردرگم‌کننده است)؛ فقط ترتیب و آیکن و نمایش/پنهان.
    sort_order: int = Column(Integer, nullable=False, default=0, server_default="0")
    icon: str | None = Column(String(10), nullable=True)
    is_active: bool = Column(Boolean, nullable=False, default=True, server_default=text("true"))

    products = relationship("Product", back_populates="category", cascade="all, delete-orphan")


class Product(Base):
    __tablename__ = "products"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    name: str = Column(String(200), nullable=False, index=True)
    description: str | None = Column(Text, nullable=True)
    price: float = Column(Float, nullable=False)          # قیمت به واحد اصلی (مثل تومان/یورو)
    currency: str = Column(String(10), default="EUR")
    stock: int = Column(Integer, default=0)        # موجودی انبار
    category_id: int | None = Column(ForeignKey("categories.id"), nullable=True)
    active: bool = Column(Boolean, default=True)
    created_at: DateTime = Column(DateTime, default=func.now())

    # ---- فیلدهای محصول دیجیتال (فروش کد به‌صورت فایل زیپ) ----
    product_type = Column(String(10), nullable=False, default="physical", server_default="physical")
    price_usdt_micro = Column(BigInteger, nullable=True)   # قیمت به میکرو-USDT (NULL = فروش با USDT ندارد)
    file_path = Column(Text, nullable=True)                # کپی محلی فایل در پوشه‌ی خصوصی
    r2_key = Column(String(255), nullable=True)            # کلید فایل در Cloudflare R2 (برای فایل‌های بزرگ)
    file_size = Column(BigInteger, nullable=True)
    version = Column(String(20), nullable=True)
    license_text = Column(Text, nullable=True)
    long_description = Column(Text, nullable=True)
    image_file_id = Column(String(255), nullable=True)   # شناسه‌ی عکس محصول در تلگرام
    image_path = Column(Text, nullable=True)              # کپی محلی عکس (در بک‌آپ هم هست)
    tags = Column(Text, nullable=True)                    # برچسب‌ها با کاما: پایتون, داشبورد
    sale_price_usdt_micro = Column(BigInteger, nullable=True)  # قیمت تخفیفی (NULL = بدون تخفیف)
    readme_content = Column(Text, nullable=True)          # متن README داخل ZIP (حداکثر ~۵۰KB)؛ برای راهنمای تحویل و AI محصول

    category = relationship("Category", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")


class ProductRelation(Base):
    """محصول مرتبط (مکمل): روی کارت محصول دکمه «محصولات مرتبط» را می‌سازد. فقط اتصال دستی مالک."""

    __tablename__ = "product_relations"

    product_id: int = Column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    related_product_id: int = Column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    sort_order: int = Column(Integer, nullable=False, default=0, server_default="0")


class ProductReview(Base):
    """نظر خریدار برای نمایش عمومی؛ فقط با رضایت خریدار ثبت و فقط پس از تأیید مالک نمایش داده می‌شود."""

    __tablename__ = "product_reviews"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    product_id: int = Column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: int = Column(BigInteger, nullable=False, index=True)
    comment: str | None = Column(Text, nullable=True)
    status: str = Column(String(10), nullable=False, default="PENDING", server_default="PENDING", index=True)
    is_anonymous: bool = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: int = Column(BigInteger, nullable=False)


class BroadcastCampaign(Base):
    """کمپین پیام همگانی (فاز C)؛ متن و گیرندگان هنگام ساخت اسنپ‌شات می‌شوند و ورکر صف را با سقف نرخ می‌فرستد."""

    __tablename__ = "broadcast_campaigns"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    kind: str = Column(String(20), nullable=False, default="broadcast", server_default="broadcast")  # broadcast | version_update
    audience: str = Column(String(20), nullable=False, default="buyers", server_default="buyers")  # buyers | all
    text: str = Column(Text, nullable=False)
    product_id: int | None = Column(ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)
    status: str = Column(String(20), nullable=False, default="QUEUED", server_default="QUEUED", index=True)  # QUEUED | RUNNING | DONE
    total_count: int = Column(Integer, nullable=False, default=0, server_default="0")
    sent_count: int = Column(Integer, nullable=False, default=0, server_default="0")
    blocked_count: int = Column(Integer, nullable=False, default=0, server_default="0")
    failed_count: int = Column(Integer, nullable=False, default=0, server_default="0")
    skipped_count: int = Column(Integer, nullable=False, default=0, server_default="0")
    created_by: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    created_at: int = Column(BigInteger, nullable=False)
    started_at: int | None = Column(BigInteger, nullable=True)
    finished_at: int | None = Column(BigInteger, nullable=True)


class BroadcastDelivery(Base):
    """وضعیت ارسال هر گیرنده در یک کمپین؛ هر ردیف حداکثر یک‌بار موفق ارسال می‌شود (resume امن بعد از ری‌استارت)."""

    __tablename__ = "broadcast_deliveries"
    __table_args__ = (UniqueConstraint("campaign_id", "user_id", name="uq_broadcast_delivery_user"),)

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    campaign_id: int = Column(ForeignKey("broadcast_campaigns.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: int = Column(BigInteger, nullable=False, index=True)
    status: str = Column(String(20), nullable=False, default="PENDING", server_default="PENDING", index=True)  # PENDING | SENT | FAILED | BLOCKED | SKIPPED
    attempts: int = Column(Integer, nullable=False, default=0, server_default="0")
    last_error: str | None = Column(String(300), nullable=True)
    sent_at: int | None = Column(BigInteger, nullable=True)


class MarketingOptOut(Base):
    """کاربری که پیام تبلیغاتی/همگانی را نمی‌خواهد؛ هنگام ساخت کمپین و هنگام ارسال دوباره چک می‌شود."""

    __tablename__ = "marketing_optouts"

    user_id: int = Column(BigInteger, primary_key=True)
    created_at: int = Column(BigInteger, nullable=False)


class ProductImage(Base):
    """عکس‌های اضافه‌ی گالری (عکس اصلی/کاور در خود Product است)."""
    __tablename__ = "product_images"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    product_id: int = Column(ForeignKey("products.id"), nullable=False, index=True)
    image_file_id = Column(String(255), nullable=True)
    image_path = Column(Text, nullable=True)
    position: int = Column(Integer, nullable=False, default=0)


class Order(Base):
    __tablename__ = "orders"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(BigInteger, index=True, nullable=False)  # Telegram user id (بزرگ‌تر از int32)
    status: str = Column(String(30), default="pending")  # pending/paid/shipped/delivered/cancelled
    total_price: float = Column(Float, nullable=False, default=0.0)
    shipping_address: str | None = Column(Text, nullable=True)
    note: str | None = Column(Text, nullable=True)
    created_at: DateTime = Column(DateTime, default=func.now())

    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")


class OrderItem(Base):
    __tablename__ = "order_items"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    order_id: int = Column(ForeignKey("orders.id"), nullable=False)
    product_id: int = Column(ForeignKey("products.id"), nullable=False)
    quantity: int = Column(Integer, nullable=False, default=1)
    unit_price: float = Column(Float, nullable=False)   # قیمت واحد در زمان سفارش

    order = relationship("Order", back_populates="items")
    product = relationship("Product", back_populates="order_items")

    __table_args__ = (UniqueConstraint("order_id", "product_id"),)


# ---------------------------------------------------------------------------
# موتور دیتابیس و session
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _engine_kwargs(url: str) -> dict:
    """تنظیمات pool فقط برای PostgreSQL؛ درایور aiosqlite این گزینه‌ها را نمی‌شناسد.

    مقادیر پیش‌فرض برای یک پروسه بات روی Railway: حداکثر ۱۰ اتصال همزمان
    (۵ ثابت + ۵ اضافه). pool_pre_ping جلوی اتصال‌های مرده بعد از ری‌استارت/قطع شبکه را می‌گیرد.
    """
    if not url.startswith("postgresql"):
        return {}
    return {
        "pool_size": _env_int("DB_POOL_SIZE", 5),
        "max_overflow": _env_int("DB_MAX_OVERFLOW", 5),
        "pool_timeout": _env_int("DB_POOL_TIMEOUT", 30),
        "pool_recycle": _env_int("DB_POOL_RECYCLE", 1800),
        "pool_pre_ping": True,
    }


engine = create_async_engine(DATABASE_URL, echo=False, **_engine_kwargs(DATABASE_URL))

async_session = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def _add_missing_columns(conn) -> None:
    """ستون‌های تعریف‌شده در مدل که در جدول موجود نیستند را اضافه می‌کند.

    create_all فقط جدول جدید می‌سازد؛ این تابع برای دیتابیس‌های قدیمی لازم است.
    فقط ستون‌هایی اضافه می‌شوند که NULL پذیرند یا مقدار پیش‌فرض سمت سرور دارند.
    """
    def _missing(sync_conn):
        insp = inspect(sync_conn)
        out = []
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            out.extend((table, col) for col in table.columns if col.name not in existing)
        return out

    for table, col in await conn.run_sync(_missing):
        if not col.nullable and col.server_default is None:
            raise RuntimeError(
                f"ستون {table.name}.{col.name} باید NULL پذیر باشد یا مقدار پیش‌فرض داشته باشد"
            )
        ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(dialect=conn.dialect)}"
        if col.server_default is not None:
            ddl += f" DEFAULT '{col.server_default.arg}'"
        await conn.execute(text(ddl))


# ستون‌هایی که آیدی تلگرام می‌گیرند. آیدی‌ها از int32 بزرگ‌ترند، پس باید BIGINT باشند.
TELEGRAM_ID_COLUMNS = (("orders", "user_id"), ("invoices", "user_id"))


async def _widen_telegram_id_columns(conn) -> None:
    """دیتابیس‌های قدیمی PostgreSQL ستون user_id را INTEGER دارند؛ آن را BIGINT می‌کند.

    ALTER روی نوع یکسان بی‌خطر و تکرارپذیر است. SQLite محدودیت int32 ندارد.
    """
    if conn.dialect.name != "postgresql":
        return
    from sqlalchemy import inspect as sa_inspect
    insp_tables = await conn.run_sync(lambda c: set(sa_inspect(c).get_table_names()))
    for table, column in TELEGRAM_ID_COLUMNS:
        if table in insp_tables:
            await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT"))


class SupportTicket(Base):
    """تیکت پشتیبانی: هر گفتگوی خریدار با مالک یک تیکت است تا تاریخچه‌اش یکجا باشد."""
    __tablename__ = "support_tickets"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(BigInteger, nullable=False, index=True)   # آیدی تلگرام خریدار
    user_name: str = Column(String(200), nullable=False, default="-")
    username: str | None = Column(String(64), nullable=True)
    status: str = Column(String(10), nullable=False, default="OPEN", index=True)  # OPEN / ANSWERED / CLOSED
    created_at: int = Column(BigInteger, nullable=False)
    updated_at: int = Column(BigInteger, nullable=False, index=True)


class SupportMessage(Base):
    __tablename__ = "support_messages"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id: int = Column(ForeignKey("support_tickets.id"), nullable=False, index=True)
    sender: str = Column(String(6), nullable=False)                 # buyer / owner
    text: str = Column(Text, nullable=False)
    created_at: int = Column(BigInteger, nullable=False)


class AiUsage(Base):
    """سهمیه و مصرف هوش مصنوعی هر کاربر در هر روز محلی فروشگاه (ماندگار؛ جایگزین حافظه).

    day = to_local(ts).toordinal() (نیمه‌شب محلی فروشگاه، مثل قبل).
    cost_micro = هزینه تخمینی مصرف به میکرو-دلار آمریکا (۱e-6 USD) از روی توکن‌های واقعی.
    """
    __tablename__ = "ai_usage"
    __table_args__ = (
        UniqueConstraint("user_id", "day", name="uq_ai_usage_user_day"),
        Index("ix_ai_usage_day", "day"),   # جمع هزینه روزانه برای سقف بودجه
    )

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(BigInteger, nullable=False)  # ایندکس مرکب یکتا (user_id, day) کافی است
    day: int = Column(Integer, nullable=False)
    calls: int = Column(Integer, nullable=False, default=0, server_default="0")
    last_call_at: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    prompt_tokens: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    completion_tokens: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    cost_micro: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    updated_at: int = Column(BigInteger, nullable=False, default=0, server_default="0")


class FsmState(Base):
    """state و data مکالمه‌ی FSM برای هر (بات، چت، کاربر) — جایگزین MemoryStorage (فاز ۶).

    کلید کامل StorageKey از aiogram را نگه می‌دارد؛ data به‌صورت JSON متنی ذخیره می‌شود
    (همه‌ی هندلرها فقط مقادیر JSON-پذیر ذخیره می‌کنند). updated_at برای پاک‌سازی دوره‌ای
    ردیف‌های کهنه در فاز نگهداری داده است.
    """
    __tablename__ = "fsm_states"
    __table_args__ = (
        UniqueConstraint(
            "bot_id", "chat_id", "user_id", "thread_id", "business_connection_id", "destiny", "is_guest",
            name="uq_fsm_states_key",
        ),
        Index("ix_fsm_states_updated_at", "updated_at"),
    )

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    bot_id: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    chat_id: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    user_id: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    thread_id: int = Column(BigInteger, nullable=False, default=0, server_default="0")
    business_connection_id: str = Column(String(128), nullable=False, default="", server_default="")
    destiny: str = Column(String(32), nullable=False, default="default", server_default="default")
    is_guest: bool = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    state: str | None = Column(String(255), nullable=True)
    data: str = Column(Text, nullable=False, default="{}", server_default="{}")
    updated_at: int = Column(BigInteger, nullable=False, default=0, server_default="0")


class AnalyticsEvent(Base):
    """رویدادهای قیف مشتری (start/product_view/invoice_created/...) برای گزارش مالک.

    فقط برای اندازه‌گیری است، نه منطق پول: ثبت آن best-effort است و نباید مسیر خرید را خراب کند.
    created_at یونیکس UTC است (هم‌سبک بقیه جدول‌ها)؛ detail حداکثر ۲۰۰ کاراکتر و بدون PII اضافه.
    """
    __tablename__ = "analytics_events"
    __table_args__ = (
        Index("ix_analytics_event_created", "event_name", "created_at"),
        Index("ix_analytics_user_created", "user_id", "created_at"),
    )

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(BigInteger, nullable=False, index=True)  # آیدی تلگرام
    event_name: str = Column(String(32), nullable=False, index=True)
    product_id: int | None = Column(Integer, nullable=True, index=True)
    invoice_id: int | None = Column(Integer, nullable=True, index=True)
    detail: str = Column(String(200), nullable=False, default="", server_default="")
    created_at: int = Column(BigInteger, nullable=False, index=True)


async def init_db() -> None:
    """ساخت جدول‌ها و افزودن ستون‌های جدید به جدول‌های قدیمی."""
    import payments.models  # noqa: F401  (ثبت جدول‌های پرداخت)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _add_missing_columns(conn)
        await _widen_telegram_id_columns(conn)


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """فاکتور session غیرهمزمان برای استفاده در هندلرها."""
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def record_analytics_event(user_id: int, event_name: str, *, product_id: int | None = None,
                                 invoice_id: int | None = None, detail: str = "",
                                 now: int | None = None) -> bool:
    """ثبت best-effort رویداد قیف؛ خطا فقط لاگ می‌شود و مسیر مشتری را نمی‌شکند."""
    try:
        async with get_session() as s:
            s.add(AnalyticsEvent(
                user_id=int(user_id), event_name=str(event_name)[:32],
                product_id=product_id, invoice_id=invoice_id,
                detail=str(detail or "")[:200],
                created_at=int(time.time()) if now is None else int(now),
            ))
        return True
    except Exception:  # noqa: BLE001 - آنالیتیکس نباید خرید/تحویل را خراب کند
        log.warning("analytics event failed name=%s user=%s", event_name, user_id, exc_info=True)
        return False
