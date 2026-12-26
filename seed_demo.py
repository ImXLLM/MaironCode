"""ورود داده‌های نمونه (seed) به دیتابیس فروشگاه.

برای اضافه کردن محصولات/دسته‌بندی‌های واقعی فروشگاه، این اسکریپت را
تكرار و یا مستقیماً با session استفاده کنید:

    python seed_demo.py

اگر قبلاً shop.db ایجاد نشده، ابتدا `python -c "import asyncio; from database import init_db; asyncio.run(init_db())"`
را اجرا کنید (یا main.py را یک بار اجرا کنید).
"""
import asyncio

from database import Category, Product, async_session, init_db


async def seed() -> None:
    await init_db()

    async with async_session() as session:
        # دسته‌بندی‌های نمونه
        cats = [
            Category(name="کتاب", description="کتاب‌های زیر و وری"),
            Category(name="لوازم الکترونیک", description="ابزارهای الکتریکی"),
            Category(name="کالاهای خانگی", description="لوازم استفاده روزانه در خانه"),
        ]
        session.add_all(cats)
        await session.flush()  # برای گرفتن id هر دسته

        # محصولات نمونه
        products = [
            Product(name="کتاب برنامه‌نویسی پایتون", price=35.0, currency="EUR", stock=50, category_id=cats[0].id, description="کتابی برای شروع برنامه‌نویسی پایتون"),
            Product(name="کتاب هوش مصنوعی", price=45.0, currency="EUR", stock=30, category_id=cats[0].id, description="مبانی هوش مصنوعی و کاربردی‌ترین روش‌ها"),
            Product(name="هدفون بی‌سیم", price=89.0, currency="EUR", stock=15, category_id=cats[1].id, description="هدفون با باتری ۲۰ ساعته"),
            Product(name="لامپ میز کار LED", price=25.0, currency="EUR", stock=40, category_id=cats[1].id, description="لامپ کم‌مصرف و با تنظیم نور"),
            Product(name="موک آپ ظرف غذا", price=12.0, currency="EUR", stock=100, category_id=cats[2].id, description="ظرف غذای قابل استفاده مجدد"),
        ]
        session.add_all(products)
        await session.commit()

        # بررسی: تعداد محصول
        from sqlalchemy import func, select
        count = await session.scalar(
            select(func.count()).select_from(Product)
        )
        print(f"✅ Seeding done. {count} محصول و {len(cats)} دسته‌بندی اضافه شد.")


if __name__ == "__main__":
    asyncio.run(seed())
