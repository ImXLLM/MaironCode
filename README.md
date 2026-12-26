# MaironCode — بات فروشگاه هوشمند تلگرام

بات فروشگاه تلگرام ساخته‌شده با [aiogram](https://docs.aiogram.dev) (v3) و
یک مدل هوش مصنوعی سازگار با OpenAI (OpenAI، OpenRouter یا Gemini).
دارای **UI دکمه‌ای برای خریدار** (منو با دکمه‌های ساده) و **دیتابیس فروشگاه**.

> راهنمای کامل فروش دیجیتال، پرداخت USDT، بک‌آپ و دیپلوی روی Railway: **[DEPLOY.md](DEPLOY.md)**

## ویژگی‌ها
- **UI دکمه‌ای برای خریدار** — منو با دکمه‌های ساده: جستجو، لیست محصول، سبد خرید، سفارشات
- **چت هوشمند** — پاسخ‌گویی با مدل هوش مصنوعی
- **دیتابیس فروشگاه (SQLite/SQLAlchemy)** — ذخیره محصولات، دسته‌بندی‌ها و سفارشات
- **function-calling** — مدل می‌تواند ابزارهای فروشگاه را مستقیماً صدا بزند
- آماده‌ی دیپلوی روی **Railway / Render**

## راه‌اندازی در محلی (Local)
1. کلون کردن مخزن:
   ```bash
   git clone https://github.com/ImXLLM/MaironCode.git
   cd MaironCode
   ```
2. ساخت محیط مجازی و نصب وابستگی‌ها:
   ```bash
   python -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. ساخت فایل `.env` از روی نمونه:
   ```bash
   cp .env.example .env
   ```
   سپس مقادیر را پر کن:
   - `BOT_TOKEN`: توکن بات از [@BotFather](https://t.me/BotFather)
   - `OPENAI_API_KEY`: کلید API مدل
   - `OPENAI_BASE_URL` و `OPENAI_MODEL`: طبق نمونه در فایل

4. وارد کردن داده‌های فروشگاه (اختیاری):
   ```bash
   python seed_demo.py
   ```

5. اجرا:
   ```bash
   python main.py
   ```

## دیپلوی روی Railway
1. در Railway یک پروژه جدید بساز و این مخزن را متصل کن.
2. متغیرهای محیطی (Environment Variables) را اضافه کن:
   - `BOT_TOKEN` — توکن بات تلگرام
   - `OPENAI_API_KEY` — کلید API مدل
   - `OPENAI_BASE_URL` — آدرس پایه‌ی API
   - `OPENAI_MODEL` — نام مدل
   - `DATABASE_URL` — (اختیاری) برای persistence داده‌ها، یک PostgreSQL اضافه کن و آدرسش را اینجا بذار
3. Railway با استفاده از `Procfile` (`worker: python main.py`) یا `Dockerfile`
   بات را اجرا می‌کند.

> ⚠️ **نکته درباره‌ی داده‌ها:** SQLite (`shop.db`) روی سرورهای Railway
> persistence ندارد — هر ری‌استارت پاک می‌شود. برای حفظ محصولات و سفارشات
> در اجرای نهایی، یک **PostgreSQL** ( یا یک attachable volume) اضافه کن و
> متغیر `DATABASE_URL` را به صورت `postgresql+asyncpg://...` تنظیم کن.

## ساختار پروژه
```
MaironCode/
├── config.py          # بارگذاری تنظیمات از .env
├── main.py            # نقطه ورود و راه‌اندازی بات
├── database.py        # دیتابیس فروشگاه (محصولات، دسته‌بندی، سفارشات)
├── seed_demo.py       # وارد کردن داده‌های نمونه فروشگاه
├── handlers/
│   ├── menu.py        # /start، /help، منو و دکمه‌های خریدار/مالک
│   ├── keyboards.py   # کیبوردها و متن دکمه‌ها
│   ├── buy.py         # خرید با USDT (صورتحساب، ارسال هش)
│   ├── purchases.py   # «خریدهای من» و دریافت دوباره
│   ├── support.py     # پشتیبانی (پیام به مالک و /reply)
│   ├── sales.py       # گزارش فروش مالک
│   ├── owner.py       # افزودن/مدیریت محصول (فقط مالک)
│   ├── owner_ui.py    # متن مراحل و کیبوردهای فرم مالک
│   └── chat.py        # چت با هوش مصنوعی (فقط در حالت AI)
├── requirements.txt
├── .env.example
├── Procfile           # دستور اجرا برای Railway
├── Dockerfile         # تصویر Docker برای deployment
└── README.md
```

## دیتابیس فروشگاه
ساخت جدول‌ها به صورت خودکار در اجرای `main.py` انجام می‌شود. برای وارد کردن
داده‌های نمونه فروشگاه:

```bash
python seed_demo.py
```

ساختار دیتابیس شامل ۴ جدول است:
- **`categories`** — دسته‌بندی‌ها
- **`products`** — محصولات (نام، قیمت، موجودی، دسته)
- **`orders`** — سفارشات (کاربر، وضعیت، آدرس، هزینه کلی)
- **`order_items`** — جزئیات سفارش (محصول، تعداد، قیمت واحد)

## تست (Tests)
```bash
pip install pytest pytest-asyncio
python -m pytest -q
```

## گام‌های انجام‌شده
- [x] گام ۱ — زیربنای بات + چت هوشمند (aiogram v3، OpenAI-compatible)
- [x] گام ۲ — تست زنده (end-to-end)
- [x] گام ۳ — دیتابیس فروشگاه (SQLite/SQLAlchemy)
- [x] گام ۴ — استارتر پکِ آماده‌ی استفاده
- [x] گام ۵ — UI دکمه‌ای برای خریدار
- [x] گام ۶ — آماده‌سازی deployment برای Railway
