"""بارگذاری تنظیمات از فایل .env.

استفاده: در ابتدای پروژه این ماژول را import کن،
تا متغیرها از فایل .env در دسترس باشند.
"""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()

# ===== توکن بات تلگرام =====
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")

# ===== تنظیمات مدل هوش مصنوعی (OpenAI-compatible) =====
OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL: str = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

# ===== دیتابیس =====
DB_PATH: str = os.getenv("DB_PATH", "shop.db")
DATABASE_URL: str = os.getenv("DATABASE_URL", f"sqlite+aiosqlite:///{DB_PATH}")

# ===== پرامپت سیستم =====
SYSTEM_PROMPT: str = (
    "شما یک دستیار فروشگاه هستید. پاسخ را مختصر، مهربان و به زبان "
    "همان زبان کاربر بده. در صورت امکان از ابزارهای فروشگاه استفاده کن."
)
