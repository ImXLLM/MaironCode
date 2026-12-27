"""مانیتورینگ و هشدار خودکار — فاز ۷.

سه کار، همه در یک حلقه‌ی سبک (هر MONITOR_INTERVAL_SECONDS، پیش‌فرض ۶۰ ثانیه):
1. چک سن آخرین ضربان موفق: پرداخت (last_beat)، بک‌آپ ساعتی و بک‌آپ کامل (last_ok).
   کهنگیِ عبور از آستانه یک بار در هر دوره هشدار مالک می‌فرستد؛ برگشت به حالت عادی هم اعلام می‌شود.
2. لاگ تجمیعی روزانه‌ی متریک RPC به‌ازای آدرس (موفق/ناموفق/محدودیت نرخ) در نیمه‌شب محلی.
3. (دستور /status در پنل مالک، بقیه‌ی تصویر را می‌دهد.)

آستانه‌ها (با env قابل تنظیم‌اند):
- زنده‌بودن حلقه پرداخت: MONITOR_PAYMENT_STALE_SECONDS روی last_beat، پیش‌فرض
  health.STALE_SECS یعنی ۱۲۰ ثانیه. (رودمپ «مثلاً ۳ تیک/۴۵ ثانیه» گفته بود؛ ولی ضربان
  در پایان تیک ثبت می‌شود و یک تیک کندِ مشروع زیر بار RPC می‌تواند از ۴۵ ثانیه رد شود
  و هشدار کاذب بسازد. ۱۲۰ ثانیه همان آستانه‌ی STALE موجود در health.py است.)
- موفق‌بودن تیک‌ها: MONITOR_PAYMENT_OK_STALE_SECONDS روی last_ok، پیش‌فرض ۹۰ ثانیه.
  قطع RPC یعنی تیک‌ها می‌چرخند ولی همه خطا می‌دهند ← last_beat تازه می‌ماند و فقط
  last_ok کهنه می‌شود؛ این چک همان را می‌گیرد (معیار قبول فاز ۷). فاصله‌ی بررسی
  پیش‌فرض ۳۰ ثانیه است پس بدترین زمان تشخیص ≈ ۹۰+۳۰ = ۱۲۰ ثانیه.
- بک‌آپ دیتابیس: MONITOR_BACKUP_STALE_SECONDS، پیش‌فرض ۲× فاصله‌ی ساعتی.
- بک‌آپ کامل: MONITOR_FULL_BACKUP_STALE_SECONDS، پیش‌فرض ۲× فاصله‌ی هفتگی.

«هیچ‌وقت ضربان ثبت نشده» با زمان شروع همین پروسه سنجیده می‌شود: تا آستانه نگذشته
هشدار نمی‌آید (فرصت بوت و اولین تیک)، و اگر پرداخت اصلاً پیکربندی نشده باشد
برای آن هشدار صادر نمی‌شود.
"""
import asyncio
import logging
import os
from types import SimpleNamespace

from sqlalchemy import func, select

from backup import DB_HEARTBEAT, DEFAULT_INTERVAL, FULL_DEFAULT_INTERVAL, FULL_HEARTBEAT
from database import AnalyticsEvent, SupportTicket, get_session
from payments import health
from payments.models import WorkerHeartbeat
from payments.networks import load_networks
from payments.rpc import METRICS
from timeutil import now_ts, to_local

log = logging.getLogger("monitoring")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("env %s نامعتبر است (%r)؛ پیش‌فرض %s اعمال شد", name, raw, default)
        return default


def fmt_age(seconds: int) -> str:
    secs = max(0, int(seconds))
    if secs < 120:
        return f"{secs} ثانیه"
    if secs < 7200:
        return f"{secs // 60} دقیقه"
    return f"{secs // 3600} ساعت و {(secs % 3600) // 60} دقیقه"


class Watchdog:
    """وضعیت هر دوره‌ی هشدار را نگه می‌دارد؛ check_once یک دور کامل بررسی است."""

    def __init__(self, bot, owner_id: int | None, *, started_at: int | None = None,
                 interval: int | None = None):
        self._bot = bot
        self._owner_id = owner_id
        self.interval = max(5, interval or _env_int("MONITOR_INTERVAL_SECONDS", 30))
        self.payment_stale = _env_int("MONITOR_PAYMENT_STALE_SECONDS", health.STALE_SECS)
        self.payment_ok_stale = _env_int("MONITOR_PAYMENT_OK_STALE_SECONDS", 90)
        self.backup_stale = _env_int("MONITOR_BACKUP_STALE_SECONDS", 2 * DEFAULT_INTERVAL)
        self.full_stale = _env_int("MONITOR_FULL_BACKUP_STALE_SECONDS", 2 * FULL_DEFAULT_INTERVAL)
        self._started_at = int(started_at) if started_at is not None else now_ts()
        self._alerted: set[str] = set()
        # هشدارهای آستانه‌ای کسب‌وکار (تیکت معطل/خطای پرداخت/حجم) با خفه‌کننده‌ی هر دسته
        self.throttle_secs = _env_int("MONITOR_ALERT_THROTTLE_SECONDS", 4 * 3600)
        self.stall_tickets = _env_int("MONITOR_STALL_TICKETS", 2)
        self.payfail_count = _env_int("MONITOR_PAYFAIL_COUNT", 3)
        self.volume_warn_mb = _env_int("MONITOR_VOLUME_MB", 400)
        self._threshold_last: dict[str, int] = {}
        self._rpc_day = to_local(now_ts()).toordinal()
        # (کلید، نام ضربان، فیلد زمان، آستانه، برچسب فارسی)
        self._checks = [
            ("payments", health.NAME, "last_beat", self.payment_stale, "حلقه پرداخت"),
            ("payments_ok", health.NAME, "last_ok", self.payment_ok_stale, "آخرین اجرای موفق پرداخت"),
            ("backup_db", DB_HEARTBEAT, "last_ok", self.backup_stale, "بک‌آپ ساعتی دیتابیس"),
            ("backup_full", FULL_HEARTBEAT, "last_ok", self.full_stale, "بک‌آپ کامل هفتگی"),
        ]

    async def _read_beats(self) -> dict[str, SimpleNamespace]:
        async with get_session() as s:
            rows = (await s.execute(select(WorkerHeartbeat))).scalars().all()
            return {r.name: SimpleNamespace(name=r.name, last_beat=r.last_beat, last_ok=r.last_ok)
                    for r in rows}

    def _effective_last(self, beats: dict, name: str, field: str) -> int:
        row = beats.get(name)
        value = getattr(row, field, None) if row is not None else None
        return int(value) if value is not None else self._started_at

    def _evaluate(self, now: int, beats: dict, payments_enabled: bool) -> dict[str, bool]:
        stale: dict[str, bool] = {}
        for key, name, field, threshold, _label in self._checks:
            if key.startswith("payments") and not payments_enabled:
                stale[key] = False   # شبکه‌ای تنظیم نشده ← حلقه‌ای هم نیست که بمیرد
                continue
            stale[key] = (now - self._effective_last(beats, name, field)) > threshold
        return stale

    async def _notify(self, text: str) -> bool:
        """True یعنی تحویل داده شد (یا مالک نیست و فقط لاگ شد) و دیگر لازم نیست تکرار شود."""
        log.warning(text)
        if self._owner_id is None:
            return True
        try:
            await self._bot.send_message(self._owner_id, text)
            return True
        except Exception:  # noqa: BLE001 - ارسال ناموفق: دور بعد دوباره تلاش می‌شود
            log.exception("could not send monitoring alert to owner")
            return False

    async def _maybe_log_rpc_daily(self, now: int) -> None:
        day = to_local(now).toordinal()
        if day == self._rpc_day:
            return
        previous = self._rpc_day
        totals = METRICS.snapshot(previous)
        if totals:
            for url in sorted(totals):
                c = totals[url]
                log.info("rpc_metrics day=%s url=%s ok=%s fail=%s rl=%s",
                         previous, url, c["ok"], c["fail"], c["rl"])
        else:
            log.info("rpc_metrics day=%s (no calls)", previous)
        METRICS.prune_before(day)
        self._rpc_day = day

    async def check_once(self, now: int | None = None) -> None:
        now = now_ts() if now is None else int(now)
        beats = await self._read_beats()
        stale = self._evaluate(now, beats, payments_enabled=bool(load_networks()))
        for key, name, field, threshold, label in self._checks:
            if stale[key] and key not in self._alerted:
                age = fmt_age(now - self._effective_last(beats, name, field))
                text = (f"🚨 هشدار مانیتورینگ: {label} کهنه شده است؛ آخرین ثبت موفق {age} پیش بوده "
                        f"(آستانه {threshold} ثانیه). وضعیت را بررسی کنید.")
                if await self._notify(text):
                    self._alerted.add(key)
            elif not stale[key] and key in self._alerted:
                self._alerted.discard(key)
                await self._notify(f"✅ مانیتورینگ: {label} به حالت عادی برگشت.")
        await self._maybe_log_rpc_daily(now)
        await self._maybe_threshold_alerts(now)

    async def _maybe_threshold_alerts(self, now: int) -> None:
        """هشدارهای آستانه‌ای فروشگاه به مالک؛ هر دسته حداکثر هر throttle_secs یک بار (ضد اسپم)."""
        hits: list[tuple[str, str]] = []
        try:
            async with get_session() as s:
                stale_tickets = int((await s.execute(
                    select(func.count(SupportTicket.id)).where(
                        SupportTicket.status == "OPEN", SupportTicket.updated_at <= now - 7200)
                )).scalar_one())
                pay_fails = int((await s.execute(
                    select(func.count(AnalyticsEvent.id)).where(
                        AnalyticsEvent.event_name == "tx_failed", AnalyticsEvent.created_at >= now - 3600)
                )).scalar_one())
            if stale_tickets >= self.stall_tickets:
                hits.append(("tickets",
                             f"🚨 هشدار پشتیبانی: {stale_tickets} تیکت بیش از ۲ ساعت بی‌پاسخ مانده است. "
                             "از پنل (تیکت‌ها) بررسی کنید."))
            if pay_fails >= self.payfail_count:
                hits.append(("payfails",
                             f"⚠️ هشدار پرداخت: در یک ساعت گذشته {pay_fails} تلاش ناموفق ثبت هش داشته‌ایم. "
                             "ممکن است کارمزد صرافی‌ها تغییر کرده باشد؛ وضعیت شبکه و RPC را بررسی کنید."))
        except Exception:  # noqa: BLE001 - هشدار فرعی نباید چک اصلی مانیتورینگ را بخواباند
            log.exception("threshold alert check (db) failed")
        try:
            from retention import storage_report

            rep = await storage_report()
            used_mb = int(rep.get("files_used_bytes") or 0) // 1_000_000
            # سقف گزارش فضا (پنل) از VOLUME_QUOTA_MB می‌آید؛ هشدار زودتر از آن در ۴۰۰MB پیش‌فرض است.
            if used_mb >= self.volume_warn_mb:
                hits.append(("volume",
                             f"🛑 خطر فضای دیسک: حجم فایل‌ها به {used_mb}MB رسیده است. "
                             "به‌زودی به سقف Volume نزدیک می‌شوید؛ محصولات قدیمی را بررسی کنید."))
        except Exception:  # noqa: BLE001
            log.exception("threshold alert check (storage) failed")
        for key, text in hits:
            if now - self._threshold_last.get(key, 0) < self.throttle_secs:
                continue
            if await self._notify(text):
                self._threshold_last[key] = now


async def run_monitor_loop(bot, owner_id: int | None) -> None:
    watchdog = Watchdog(bot, owner_id)
    if owner_id is None:
        log.warning("هشدار مانیتورینگ مالک ندارد (OWNER_TELEGRAM_ID تنظیم نشده)؛ فقط در لاگ می‌آید")
    log.info("مانیتورینگ فعال شد: بررسی هر %s ثانیه، آستانه پرداخت %ss (موفق %ss)، بک‌آپ %ss، کامل %ss",
             watchdog.interval, watchdog.payment_stale, watchdog.payment_ok_stale,
             watchdog.backup_stale, watchdog.full_stale)
    while True:
        try:
            await watchdog.check_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - خودِ مانیتورینگ نباید بمیرد
            log.exception("monitor check failed")
        await asyncio.sleep(watchdog.interval)
