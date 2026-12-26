# MaironCode — Telegram AI Chat Bot

بات چت هوشمند تلگرام ساخته‌شده با [aiogram](https://docs.aiogram.dev) (v3) و
یک مدل زبانی سازگار با OpenAI (OpenAI، OpenRouter یا Gemini).

## ویژگی‌ها
- پاسخ‌گویی به پیام‌های متنی با مدل هوش مصنوعی
- **دیتابیس فروشگاه (SQLite/SQLAlchemy)** — ذخیره محصولات، دسته‌بندی‌ها و سفارشات
- نگه‌داشتن تاریخچه مکالمه به ازای هر کاربر (در حافظه)
- دستورات: `/start`، `/help`، `/clear`
- آماده‌ی دیپلوی روی Railway / Render

## راه‌اندازی در محلی (Local)
1. کلون کردن مخزن:
   ```bash
   git clone https://github.com/ImXLLM/MaironCode.git
   cd MaironCode
   ```
2. ساخت محیط مجازی و نصب وابستگی‌ها:
   ```bash
   python -m venv .venv
   source .venv/bin/activate        # در ویندوز: .venv\Scripts\activate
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

4. اجرا:
   ```bash
   python main.py
   ```

## دیپلوی روی Railway
1. در Railway یک پروژه جدید بساز و این مخزن را متصل کن.
2. متغیرهای محیطی (Environment Variables) را اضافه کن:
   `BOT_TOKEN`، `OPENAI_API_KEY`، `OPENAI_BASE_URL`، `OPENAI_MODEL`
3. Railway به‌طور خودکار `Procfile` را می‌بیند و با `worker: python main.py` اجرا می‌کند.

## ساختار پروژه
```
MaironCode/
├── config.py          # بارگذاری تنظیمات از .env
├── main.py            # نقطه ورود و راه‌اندازی بات
├── database.py        # دیتابیس SQLite (محصولات، دسته‌بندی، سفارشات)
├── seed_demo.py       # وارد کردن داده‌های نمونه فروشگاه
├── handlers/
│   ├── common.py      # /start و /help
│   └── chat.py        # چت با مدل + تاریخچه + /clear
├── requirements.txt
├── .env.example
├── Procfile           # دستور اجرا برای Railway
└── README.md
```

## دیتابیس فروشگاه
برای راه‌اندازی دیتابیس و وارد کردن داده‌های نمونه فروشگاه:

```bash
# ساخت جدول‌ها (به صورت خودکار در اجرای main.py هم انجام می‌شود)
python -c "import asyncio; from database import init_db; asyncio.run(init_db())"

# وارد کردن محصولات و دسته‌بندی‌های نمونه
python seed_demo.py
```

ساختار دیتابیس شامل ۴ جدول است:
- **`categories`** — دسته‌بندی‌ها
- **`products`** — محصولات (نام، قیمت، موجودی، دسته)
- **`orders`** — سفارشات (کاربر، وضعیت، آدرس، هزینه کلی)
- **`order_items`** — جزئیات سفارش (محصول، تعداد، قیمت واحد)

برای تغییر به PostgreSQL (در Railway/Render) کافی است متغیر `DATABASE_URL` را
به صورت `postgresql+asyncpg://...` تنظیم کنی.

## تست (Tests)
تست‌های end-to-end بدون نیاز به توکن واقعی اجرا می‌شوند (بک‌اند تلگرام با
`BotTestEnvironment` شبیه‌سازی و کلاینت OpenAI با نسخه جعلی جایگزین می‌شود):

```bash
pip install pytest pytest-asyncio
python -m pytest -q
```

این تست‌ها موارد زیر را پوشش می‌دهند:
- اتصال هندلرها (`main.dp`)
- دستورات `/start`، `/help`، `/clear`
- جریان چت با مدل و رشد/پاک‌سازی تاریخچه
- اینکه دستورات به مدل فرستاده نمی‌شوند
- تقسیم پیام‌های طولانی (`_split`)

## گام‌های بعدی (نقشه راه)
### ✅ انجام‌شده
- [x] **گام ۱** — زیربنای بات + چت هوشمند (aiogram v3، OpenAI-compatible)
- [x] **گام ۲** — تست زنده (end-to-end) بدون نیاز به توکن واقعی
- [x] **گام ۳** — دیتابیس فروشگاه (SQLite/SQLAlchemy): محصولات، دسته‌بندی، سفارشات

### 📋 در صف
- [ ] ابزارهای فروشگاه: جستجوی محصول، نمایش موجودی، محاسبه قیمت
- [ ] تبدیل دستورالهای کاربر به تسک (خرید، بررسی موجودی، وضعیت سفارش)
- [ ] مدیریت خطا و محدودیت نرخ (rate limit)
- [ ] دستورات بیشتر و منوی اینلاین
- [ ] پشتیبانی از صوت/تصویر
