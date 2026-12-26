"""بارگذاری تنظیمات از متغیرهای محیطی (فایل .env)."""
import os

from dotenv import load_dotenv

# بارگذاری فایل .env (اگر وجود داشته باشد)
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
SHOP_TIMEZONE = os.getenv("SHOP_TIMEZONE", "Africa/Cairo")  # منطقه‌ی زمانی فروشگاه برای نمایش و گزارش‌ها
SHOP_NAME = os.getenv("SHOP_NAME", "فروشگاه دیجیتال")  # نامی که هوش مصنوعی خودش را با آن معرفی می‌کند
