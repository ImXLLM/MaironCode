"""ثبت یک محصول دیجیتال از خط فرمان.

نمونه:
  python add_product.py --name "قالب داشبورد" --price 25 --file ./dashboard.zip \\
      --version 1.0.0 --description "قالب کامل" --license "استفاده شخصی"
"""
import argparse
import asyncio

from database import init_db
from payments.catalog import add_digital_product
from payments.usdt import PaymentError


async def main() -> None:
    parser = argparse.ArgumentParser(description="ثبت محصول دیجیتال با قیمت USDT")
    parser.add_argument("--name", required=True)
    parser.add_argument("--price", required=True, help="قیمت به USDT، مثلاً 25 یا 12.5")
    parser.add_argument("--file", required=True, help="مسیر فایل زیپ")
    parser.add_argument("--description", default="")
    parser.add_argument("--version", default=None)
    parser.add_argument("--license", dest="license_text", default=None)
    args = parser.parse_args()

    await init_db()
    try:
        p = await add_digital_product(
            name=args.name, price_usdt=args.price, file_path=args.file,
            description=args.description, version=args.version, license_text=args.license_text,
        )
    except PaymentError as exc:
        raise SystemExit(f"خطا: {exc}")
    print(f"✅ محصول ثبت شد. شناسه={p.id}  قیمت={args.price} USDT  حجم={p.file_size} بایت")


if __name__ == "__main__":
    asyncio.run(main())
