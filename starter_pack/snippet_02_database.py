"""دیتابیس فروشگاه (SQLite با SQLAlchemy).

برای راه‌اندازی: ابتدا init_db() را فراخوانی کن
(یا main.py را یک بار اجرا کن — خودکار می‌سازد).
سپس از get_session() برای دسترسی به دیتابیس استفاده کن.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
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

from snippet_01_config import DATABASE_URL


class Base(DeclarativeBase):
    pass


class Category(Base):
    """دسته‌بندی محصولات."""
    __tablename__ = "categories"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    name: str = Column(String(100), nullable=False, unique=True)
    description: Optional[str] = Column(Text, nullable=True)

    products = relationship("Product", back_populates="category")


class Product(Base):
    """محصول فروشگاه."""
    __tablename__ = "products"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    name: str = Column(String(200), nullable=False, index=True)
    description: Optional[str] = Column(Text, nullable=True)
    price: float = Column(Float, nullable=False)
    currency: str = Column(String(10), default="EUR")
    stock: int = Column(Integer, default=0)
    category_id: Optional[int] = Column(ForeignKey("categories.id"), nullable=True)
    active: bool = Column(Boolean, default=True)
    created_at: DateTime = Column(DateTime, default=func.now())

    category = relationship("Category", back_populates="products")


class Order(Base):
    """سفارش کاربر."""
    __tablename__ = "orders"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(Integer, index=True, nullable=False)
    status: str = Column(String(30), default="pending")
    total_price: float = Column(Float, nullable=False, default=0.0)
    shipping_address: Optional[str] = Column(Text, nullable=True)
    note: Optional[str] = Column(Text, nullable=True)
    created_at: DateTime = Column(DateTime, default=func.now())

    items = relationship("OrderItem", back_populates="order")


class OrderItem(Base):
    """جزئیات یک محصول در یک سفارش."""
    __tablename__ = "order_items"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    order_id: int = Column(ForeignKey("orders.id"), nullable=False)
    product_id: int = Column(ForeignKey("products.id"), nullable=False)
    quantity: int = Column(Integer, nullable=False, default=1)
    unit_price: float = Column(Float, nullable=False)

    order = relationship("Order", back_populates="items")

    __table_args__ = (UniqueConstraint("order_id", "product_id"),)


# ===== موتور و session =====
engine = create_async_engine(DATABASE_URL, echo=False)
async_session = async_sessionmaker(
    bind=engine, class_=AsyncSession, expire_on_commit=False
)


async def init_db() -> None:
    """ساخت همه جدول‌ها."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """فاکتور session غیرهمزمان."""
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
