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

# داده‌ها در دیتابیس (PostgreSQL از طریق DATABASE_URL) و فایل‌های زیپ روی volume ذخیره می‌شوند.
# مسیر volume را در Railway روی /data بگذار و DIGITAL_STORAGE_DIR=/data/products را تنظیم کن.

# دستور اجرا (همان Procfile)
CMD ["python", "main.py"]
