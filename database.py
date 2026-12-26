"""مدیریت دیتابیس SQLite برای فروشگاه آنلاین.

استفاده از SQLAlchemy (async) برای ذخیره‌سازی دائمی:
- محصولات، دسته‌بندی‌ها، سفارشات و جزئیات سفارش.

برای اجرا: ابتدا `init_db()` را فراخوانی کن (یا از `create_tables()` استفاده کن).
سپس برایتهر끈 از `get_session()` برای دسترسی به دیتابیس استفاده کن.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, Optional

from sqlalchemy import (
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
    description: Optional[str] = Column(Text, nullable=True)

    products = relationship("Product", back_populates="category", cascade="all, delete-orphan")


class Product(Base):
    __tablename__ = "products"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    name: str = Column(String(200), nullable=False, index=True)
    description: Optional[str] = Column(Text, nullable=True)
    price: float = Column(Float, nullable=False)          # قیمت به واحد اصلی (مثل تومان/یورو)
    currency: str = Column(String(10), default="EUR")
    stock: int = Column(Integer, default=0)        # موجودی انبار
    category_id: Optional[int] = Column(ForeignKey("categories.id"), nullable=True)
    active: bool = Column(Boolean, default=True)
    created_at: DateTime = Column(DateTime, default=func.now())

    category = relationship("Category", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")


class Order(Base):
    __tablename__ = "orders"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(Integer, index=True, nullable=False)  # Telegram user id
    status: str = Column(String(30), default="pending")  # pending/paid/shipped/delivered/cancelled
    total_price: float = Column(Float, nullable=False, default=0.0)
    shipping_address: Optional[str] = Column(Text, nullable=True)
    note: Optional[str] = Column(Text, nullable=True)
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


async def init_db() -> None:
    """ساخت همه جدول‌ها (ابدأ کردن دیتابیس)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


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
