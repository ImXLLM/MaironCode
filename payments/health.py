"""ضربان حلقه‌ی پرداخت: نشان می‌دهد worker زنده است و کار می‌کند.

وضعیت‌ها:
- OK: اجرای اخیر انجام شده و بدون خطا بوده
- STALE: مدتی است ضربانی ثبت نشده (ربات خاموش، قفل‌شده یا کرش کرده)
- NEVER: هنوز هیچ اجرایی ثبت نشده (مثلاً هیچ شبکه‌ای تنظیم نشده)

نکته: ضربان فقط وقتی دیده می‌شود که کسی وضعیت را بخواهد. پایش خودکار بیرونی (مثلاً Railway) را هم فعال کنید.
"""
from __future__ import annotations

from dataclasses import dataclass

from database import get_session
from payments.models import WorkerHeartbeat

NAME = "payments"
STALE_SECS = 120          # حلقه هر ۱۵ ثانیه می‌چرخد؛ ۲ دقیقه سکوت یعنی مشکل
ERROR_MAX = 300


@dataclass(frozen=True)
class HealthStatus:
    state: str             # OK / STALE / NEVER
    last_beat: int | None
    last_ok: int | None
    last_error: str | None


def classify(row: WorkerHeartbeat | None, now: int) -> str:
    if row is None:
        return "NEVER"
    if now - row.last_beat > STALE_SECS:
        return "STALE"
    return "OK"


async def record_beat(now: int, error: str | None = None, name: str = NAME) -> None:
    async with get_session() as s:
        row = await s.get(WorkerHeartbeat, name)
        if row is None:
            row = WorkerHeartbeat(name=name, last_beat=now)
            s.add(row)
        row.last_beat = now
        if error is None:
            row.last_ok = now
            row.last_error = None
        else:
            row.last_error = error[:ERROR_MAX]


async def read_status(now: int, name: str = NAME) -> HealthStatus:
    async with get_session() as s:
        row = await s.get(WorkerHeartbeat, name)
    return HealthStatus(
        state=classify(row, now),
        last_beat=row.last_beat if row else None,
        last_ok=row.last_ok if row else None,
        last_error=row.last_error if row else None,
    )
