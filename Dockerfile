# ===== تصویری برای اجرای بات روی Railway / Render =====
FROM python:3.12-slim

# تنظیمات اجرا
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# نصب وابستگی‌های پایه
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# نصب وابستگی‌ها (با استفاده از cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# کپی کل پروژه
COPY . .

# دیتابیس در مسیر قابل‌الحاق (Railway فایل‌هایเรكتبرا跇 نگه نمی‌دارد)
# برای persistence داده‌ها، روی PostgreSQL استفاده کن (DATABASE_URL متغیر محیطی)

# دستور اجرا (همان Procfile)
CMD ["python", "main.py"]
