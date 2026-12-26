# MaironCode — Telegram AI Chat Bot

بات چت هوشمند تلگرام ساخته‌شده با [aiogram](https://docs.aiogram.dev) (v3) و
یک مدل زبانی سازگار با OpenAI (OpenAI، OpenRouter یا Gemini).

## ویژگی‌ها
- پاسخ‌گویی به پیام‌های متنی با مدل هوش مصنوعی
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
├── handlers/
│   ├── common.py      # /start و /help
│   └── chat.py        # چت با مدل + تاریخچه + /clear
├── requirements.txt
├── .env.example
├── Procfile           # دستور اجرا برای Railway
└── README.md
```

## گام‌های بعدی (نقشه راه)
- [ ] ذخیره تاریخچه در دیتابیس (مثل SQLite/Redis) به‌جای حافظه
- [ ] مدیریت خطا و محدودیت نرخ (rate limit)
- [ ] دستورات بیشتر و منوی اینلاین
- [ ] پشتیبانی از صوت/تصویر
