"""محدودکننده‌ی نرخ خروجی/ورودی تلگرام — فاز ۶.

سقف عملی تلگرام برای بات حدود ۳۰ پیام/ثانیه است؛ در مقیاس فعلی فروشگاه فشار واقعی
وجود ندارد (شبیه‌سازی: زیر ۱ پیام/ثانیه). پس طبق رودمپ middleware سبک آماده می‌شود
و با env روشن/تنظیم می‌شود؛ پیش‌فرض هر دو گیت خاموش‌اند تا رفتار فعلی دست‌نخورده بماند:

- TELEGRAM_MIN_INTERVAL_SECONDS: حداقل فاصله‌ی دو آپدیت از یک کاربر (ضدفلاد).
- TELEGRAM_GLOBAL_RATE_PER_SEC: سقف سراسری نرخ پردازش آپدیت (باکت توکن آماده برای
  مسیرهای ارسال انبوه worker هم قابل استفاده است).

آپدیت ردشده drop می‌شود (handler صدا زده نمی‌شود) و فقط لاگ debug می‌خورد؛
پاسخ «صبر کنید» به کاربر فرستاده نمی‌شود تا خودش ترافیک نسازد.
"""
import asyncio
import logging
import os
import time

from aiogram import BaseMiddleware

log = logging.getLogger("ratelimit")

_MAX_TRACKED = 10_000  # سقف حافظه‌ی آخرین-زمان هر کاربر در middleware


class AsyncTokenBucket:
    """باکت توکن ساده: نرخ پایدار rate_per_sec با burst تا capacity."""

    def __init__(self, rate_per_sec: float, capacity: float | None = None):
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec باید مثبت باشد")
        self.rate = float(rate_per_sec)
        self.capacity = float(capacity if capacity is not None else max(1, int(rate_per_sec)))
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
                self._updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = (1.0 - self._tokens) / self.rate
            await asyncio.sleep(max(wait, 0.001))


def _extract_ids(event) -> tuple[int, int]:
    inner = getattr(event, "event", event)  # Update.event یا خود پیام/کالبک
    chat = getattr(inner, "chat", None) or getattr(getattr(inner, "message", None), "chat", None)
    user = getattr(inner, "from_user", None)
    return (int(getattr(chat, "id", 0) or 0), int(getattr(user, "id", 0) or 0))


class ThrottleMiddleware(BaseMiddleware):
    """Outer middleware روی update: گیت فاصله‌ی هر کاربر + نرخ سراسری (هر دو env-gated)."""

    def __init__(self, min_interval: float = 0.0, global_rate: float = 0.0):
        self.min_interval = max(0.0, float(min_interval))
        self.bucket = AsyncTokenBucket(global_rate) if global_rate > 0 else None
        self._last_seen: dict[tuple[int, int], float] = {}

    async def __call__(self, handler, event, data):
        if self.min_interval <= 0 and self.bucket is None:
            return await handler(event, data)
        now = time.monotonic()
        if self.min_interval > 0:
            key = _extract_ids(event)
            last = self._last_seen.get(key)
            if last is not None and now - last < self.min_interval:
                log.debug("throttled update from chat=%s user=%s", key[0], key[1])
                return None
            if len(self._last_seen) > _MAX_TRACKED:
                self._last_seen.clear()
            self._last_seen[key] = now
        if self.bucket is not None:
            await self.bucket.acquire()
        return await handler(event, data)


def _env_float(name: str) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        log.warning("env %s نامعتبر است (%r)؛ خاموش فرض شد", name, raw)
        return 0.0


def throttle_middleware_from_env() -> ThrottleMiddleware:
    return ThrottleMiddleware(
        min_interval=_env_float("TELEGRAM_MIN_INTERVAL_SECONDS"),
        global_rate=_env_float("TELEGRAM_GLOBAL_RATE_PER_SEC"),
    )
