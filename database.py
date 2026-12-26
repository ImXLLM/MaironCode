"""مدیریت دیتابیس SQLite برای فروشگاه آنلاین.

استفاده از SQLAlchemy (async) برای ذخیره‌سازی دائمی:
- محصولات، دسته‌بندی‌ها، سفارشات و جزئیات سفارش.

برای اجرا: ابتدا `init_db()` را فراخوانی کن (یا از `create_tables()` استفاده کن).
سپس برایتهر끈 از `get_session()` برای دسترسی به دیتابیس استفاده کن.
"""
from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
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

    category = relationship("Category", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")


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

engine = create_async_engine(DATABASE_URL, echo=False)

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
