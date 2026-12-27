"""نگهداری داده و رشد دیتابیس — فاز ۸.

سیاست (داده‌ی مالی هرگز گم نمی‌شود، فقط سرد می‌شود):
1. رویدادهای قدیمی فاکتور (پیش‌فرض: قدیمی‌تر از ۳۶۵ روز) به فایل آرشیو `.jsonl.gz`
   + مانیفست (شمارش + SHA-256) صادر و بعد از fsync از جدول داغ حذف می‌شوند.
2. فاکتورهای EXPIRED قدیمی (پیش‌فرض: مهلتشان بیش از ۹۰ روز گذشته) هم اول رویدادهایشان
   آرشیو می‌شود، بعد خود فاکتور حذف. فاکتوری که PaymentIssue یا ConsumedTransfer به آن
   ارجاع می‌دهد دست‌نخورده می‌ماند (رجوع دستی/پشتیبانی ممکن است لازم شود).
3. ردیف‌های `ai_usage` قدیمی‌تر از پنجره‌ی نگهداری (پیش‌فرض: فقط امروز و دیروزِ محلی
   فروشگاه می‌مانند؛ حداقل ۲ روز) پاک می‌شوند — سهمیه و سقف بودجه فقط به روز جاری
   نیاز دارند و چک فاصله‌ی فراخوانی به ردیف دیروز هم احتیاج دارد؛ داده‌ی مالی نیست.
4. ردیف‌های FSM خالی‌مانده‌ی قدیمی (پیش‌فرض ۳۰ روز) همیشه پاک می‌شوند — state مکالمه
   داده‌ی مالی نیست.
5. گزارش رشد: شمار ردیف هر جدول + حجم دیتابیس به‌صورت خط لاگ ساخت‌یافته (مقایسه در فاز ۱۱).
6. گزارش فضا برای پنل مالک: حجم دیتابیس و فایل‌های Volume در برابر سقف ۵۰۰MB
   پلن رایگان (`VOLUME_QUOTA_MB`)، با باقی‌مانده‌ی هر دو — همیشه جلوی چشم مالک.

ایمنی حذف: بک‌آپ کامل فقط فایل‌های سطح بالای پوشه محصول را برمی‌دارد، پس فایل آرشیو
مستقیم داخل همان پوشه نوشته می‌شود تا خودکار داخل بک‌آپ کامل بیفتد. صادرات و حذف در دو
فاز جدا هستند: اگر صادرات در هر نقطه شکست بخورد (دیسک پر، مجوز)، هیچ ردیفی حذف نمی‌شود.
عملیات مالیِ حذف با RETENTION_ENABLED=1 روشن می‌شود (پیش‌فرض خاموش = فقط شمارش و لاگ)؛
پاک‌سازی `ai_usage`/FSM و گزارش رشد همیشه فعال‌اند (غیرمالی‌اند).
"""
import asyncio
import gzip
import hashlib
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from pathlib import Path

from sqlalchemy import delete, func, select

from database import AiUsage, AnalyticsEvent, Base, FsmState, SupportTicket, get_session
from payments import catalog
from payments.models import ConsumedTransfer, Invoice, InvoiceEvent, PaymentIssue
from timeutil import now_ts, to_local

log = logging.getLogger("retention")

BATCH = 1000
DAY = 86_400


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("env %s نامعتبر است (%r)؛ پیش‌فرض %s اعمال شد", name, raw, default)
        return default


def _archive_dir() -> Path:
    explicit = os.getenv("RETENTION_ARCHIVE_DIR", "").strip()
    folder = Path(explicit) if explicit else Path(catalog.DEFAULT_STORAGE_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _stamp(now: int) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


async def _events_page(conditions: list, after_id: int) -> list[InvoiceEvent]:
    async with get_session() as s:
        return list((await s.execute(
            select(InvoiceEvent)
            .where(*conditions, InvoiceEvent.id > after_id)
            .order_by(InvoiceEvent.id)
            .limit(BATCH))).scalars().all())


async def _export_events(conditions: list, archive_dir: Path, tag: str, now: int) -> dict | None:
    """صادرات رویدادهای منطبق به فایل آرشیو (بدون هیچ حذف از دیتابیس). None یعنی چیزی نبود."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    tmp = archive_dir / f".retention-{tag}-{_stamp(now)}-{os.getpid()}.tmp.gz"
    final = archive_dir / f"retention-{tag}-{_stamp(now)}.jsonl.gz"
    count = 0
    max_id = 0
    try:
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            while True:
                page = await _events_page(conditions, max_id)
                if not page:
                    break
                for ev in page:
                    fh.write(json.dumps(
                        {"id": ev.id, "invoice_id": ev.invoice_id, "at": ev.at,
                         "kind": ev.kind, "detail": ev.detail}, ensure_ascii=False) + "\n")
                    count += 1
                    max_id = max(max_id, ev.id)
        if count == 0:
            tmp.unlink(missing_ok=True)
            return None
        fd = os.open(tmp, os.O_RDWR)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    hasher = hashlib.sha256()
    with final.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            hasher.update(chunk)
    sha = hasher.hexdigest()
    manifest = {"file": final.name, "count": count, "max_id": max_id,
                "sha256": sha, "created_at": now, "tag": tag}
    (archive_dir / f"{final.name}.manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("retention archive exported file=%s count=%s sha256=%s", final.name, count, sha[:12])
    return {**manifest, "path": str(final)}


async def _delete_exported_events(conditions: list, max_id: int, expected: int) -> int:
    """حذف دقیقاً همان ردیف‌هایی که صادر شدند (id <= max_id) در بچ‌های کوچک."""
    deleted = 0
    while True:
        async with get_session() as s:
            ids = list((await s.execute(
                select(InvoiceEvent.id)
                .where(*conditions, InvoiceEvent.id <= max_id)
                .order_by(InvoiceEvent.id).limit(BATCH))).scalars().all())
            if not ids:
                break
            res = await s.execute(delete(InvoiceEvent).where(InvoiceEvent.id.in_(ids)))
            deleted += res.rowcount or 0
    if deleted != expected:
        log.error("retention delete mismatch: exported=%s deleted=%s (archive file is authoritative)",
                  expected, deleted)
    return deleted


async def archive_invoice_events(before_ts: int, archive_dir: Path | None = None,
                                 now: int | None = None) -> dict:
    """آرشیو سرد رویدادهای قدیمی‌تر از before_ts و حذفشان از جدول داغ."""
    conditions = [InvoiceEvent.at < before_ts]
    exported = await _export_events(conditions, archive_dir or _archive_dir(), "events",
                                    now_ts() if now is None else now)
    if exported is None:
        return {"exported": 0, "deleted": 0, "path": None}
    deleted = await _delete_exported_events(conditions, exported["max_id"], exported["count"])
    return {"exported": exported["count"], "deleted": deleted, "path": exported["path"]}


def _expired_candidates_stmt(before_ts: int):
    has_issue = select(PaymentIssue.id).where(PaymentIssue.invoice_id == Invoice.id).exists()
    has_transfer = (select(ConsumedTransfer.chain_id)
                    .where(ConsumedTransfer.invoice_id == Invoice.id).exists())
    return (select(Invoice.id)
            .where(Invoice.status == "EXPIRED", Invoice.expires_at < before_ts,
                   ~has_issue, ~has_transfer)
            .order_by(Invoice.id))


async def prune_expired_invoices(before_ts: int, archive_dir: Path | None = None,
                                 now: int | None = None) -> dict:
    """حذف فاکتورهای EXPIRED قدیمی پس از آرشیو رویدادهایشان (بدون ارجاع باز)."""
    async with get_session() as s:
        candidate_ids = list((await s.execute(_expired_candidates_stmt(before_ts))).scalars().all())
    if not candidate_ids:
        return {"invoices": 0, "events_archived": 0, "path": None}
    conditions = [InvoiceEvent.invoice_id.in_(candidate_ids)]
    exported = await _export_events(conditions, archive_dir or _archive_dir(), "expired",
                                    now_ts() if now is None else now)
    events_archived = 0
    if exported is not None:
        await _delete_exported_events(conditions, exported["max_id"], exported["count"])
        events_archived = exported["count"]
    deleted = 0
    for i in range(0, len(candidate_ids), BATCH):
        chunk = candidate_ids[i:i + BATCH]
        async with get_session() as s:
            res = await s.execute(delete(Invoice).where(Invoice.id.in_(chunk)))
            deleted += res.rowcount or 0
    log.info("retention pruned expired invoices=%s events_archived=%s", deleted, events_archived)
    return {"invoices": deleted, "events_archived": events_archived,
            "path": exported["path"] if exported else None}


async def prune_stale_fsm_states(before_ts: int) -> int:
    async with get_session() as s:
        res = await s.execute(delete(FsmState).where(FsmState.updated_at < before_ts))
        return res.rowcount or 0


async def prune_stale_ai_usage(before_day: int) -> int:
    """حذف دسته‌ای ردیف‌های ai_usage با day < before_day (ترتیب روز/شناسه).

    دسته‌ای حذف می‌شود تا بک‌لاگ احتمالی (اگر مدتی prune اجرا نشده باشد) در یک
    تراکنش بزرگ قفل ایجاد نکند.
    """
    deleted = 0
    while True:
        async with get_session() as s:
            ids = list((await s.execute(
                select(AiUsage.id)
                .where(AiUsage.day < before_day)
                .order_by(AiUsage.day, AiUsage.id)
                .limit(BATCH))).scalars().all())
            if not ids:
                break
            res = await s.execute(delete(AiUsage).where(AiUsage.id.in_(ids)))
            deleted += res.rowcount or 0
    if deleted:
        log.info("retention pruned stale ai_usage rows=%s before_day=%s", deleted, before_day)
    return deleted


async def prune_stale_analytics_events(before_ts: int) -> int:
    """حذف دسته‌ای رویدادهای قدیمی analytics (غیرمالی؛ الگوی همان prune_stale_ai_usage)."""
    deleted = 0
    while True:
        async with get_session() as s:
            ids = list((await s.execute(
                select(AnalyticsEvent.id)
                .where(AnalyticsEvent.created_at < before_ts)
                .order_by(AnalyticsEvent.created_at, AnalyticsEvent.id)
                .limit(BATCH))).scalars().all())
            if not ids:
                break
            res = await s.execute(delete(AnalyticsEvent).where(AnalyticsEvent.id.in_(ids)))
            deleted += res.rowcount or 0
    if deleted:
        log.info("retention pruned stale analytics_events rows=%s before_ts=%s", deleted, before_ts)
    return deleted


async def growth_report() -> dict:
    """شمار ردیف هر جدول + حجم دیتابیس (برای مقایسه‌ی ماهانه‌ی فاز ۱۱)."""
    from database import engine

    counts: dict[str, int] = {}
    async with get_session() as s:
        for table in Base.metadata.sorted_tables:
            counts[table.name] = (await s.execute(
                select(func.count()).select_from(table))).scalar_one()
    total_bytes: int | None = None
    try:
        if engine.url.get_dialect().name == "postgresql":
            async with get_session() as s:
                total_bytes = (await s.execute(
                    select(func.pg_database_size(func.current_database())))).scalar_one()
        else:
            async with engine.connect() as conn:
                page_count = (await conn.exec_driver_sql("PRAGMA page_count")).scalar_one()
                page_size = (await conn.exec_driver_sql("PRAGMA page_size")).scalar_one()
                total_bytes = int(page_count) * int(page_size)
    except Exception:  # noqa: BLE001 - گزارش رشد نباید حلقه را بکشد
        log.exception("could not measure database size")
    report = {"at": now_ts(), "total_bytes": total_bytes, "tables": counts}
    log.info("db_growth total_bytes=%s tables=%s", total_bytes,
             json.dumps(counts, sort_keys=True))
    return report


def _dir_usage(path: Path) -> tuple[int, int]:
    """(بایت، تعداد فایل) بازگشتیِ یک پوشه؛ خطای یک فایل کل گزارش را خراب نمی‌کند."""
    total = 0
    count = 0
    if not path.exists():
        return 0, 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += Path(root, name).stat().st_size
                count += 1
            except OSError:
                continue
    return total, count


def _archive_usage(product_dir: Path) -> tuple[int, int]:
    """حجم آرشیوهای سرد retention در سطح بالای پوشه محصول (همان‌جا نوشته می‌شوند)."""
    total = 0
    count = 0
    if not product_dir.exists():
        return 0, 0
    for f in product_dir.iterdir():
        try:
            if f.is_file() and f.name.startswith("retention-") and (
                    f.name.endswith(".jsonl.gz") or f.name.endswith(".manifest.json")):
                total += f.stat().st_size
                count += 1
        except OSError:
            continue
    return total, count


def _top_level_usage(root: Path, skip_dirs: tuple[Path, ...]) -> int:
    """حجم فایل‌های مستقیم زیر root (به‌جز پوشه‌های محصول/عکس)؛ برای «سایر» خارج از /data."""
    total = 0
    if not root.exists():
        return 0
    skip = {str(p) for p in skip_dirs}
    for entry in root.iterdir():
        try:
            if entry.is_file() and str(entry.parent) not in skip:
                total += entry.stat().st_size
        except OSError:
            continue
    return total


def _disk_usage(path: Path) -> tuple[int | None, int | None]:
    """(کل، آزاد) دیسکِ شامل path؛ نزدیک‌ترین والد موجود را امتحان می‌کند."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return int(usage.total), int(usage.free)
    except OSError:
        return None, None


async def storage_report(storage_dir: Path | None = None, image_dir: Path | None = None,
                         quota_mb: int | None = None) -> dict:
    """گزارش فضای دیتابیس + Volume فایل‌ها در برابر سقف پلن رایگان (۵۰۰MB پیش‌فرض).

    دیتابیس (Postgres/SQLite) و فایل‌های روی Volume دو سطل جدا هستند؛ برای هر دو
    «باقی‌مانده از سقف» برگردانده می‌شود تا مالک همیشه بداند چقدر جا دارد.
    """
    quota = int(quota_mb) if quota_mb is not None else _env_int("VOLUME_QUOTA_MB", 500)
    if quota <= 0:
        quota = 500
    quota_bytes = quota * 1_000_000

    try:
        growth = await growth_report()
        db_bytes = growth.get("total_bytes")
        table_counts = growth.get("tables") or {}
    except Exception:  # noqa: BLE001 - گزارش فضا نباید پنل را بکشد؛ مالک «نامشخص» می‌بیند
        log.warning("storage_report: growth_report failed", exc_info=True)
        db_bytes = None
        table_counts = {}

    prod_dir = Path(storage_dir) if storage_dir is not None else Path(catalog.DEFAULT_STORAGE_DIR)
    img_dir = Path(image_dir) if image_dir is not None else catalog.image_dir()
    volume_root = img_dir.parent if img_dir.parent == prod_dir.parent else prod_dir.parent

    products_bytes, products_count = await asyncio.to_thread(_dir_usage, prod_dir)
    images_bytes, images_count = await asyncio.to_thread(_dir_usage, img_dir)
    archives_bytes, archives_count = await asyncio.to_thread(_archive_usage, prod_dir)
    if str(volume_root) == "/data":
        root_bytes, _root_count = await asyncio.to_thread(_dir_usage, volume_root)
    else:
        # خارج از Railway کل دیسک را اسکن نکن؛ فقط فایل‌های هم‌سطح پوشه‌های محصول/عکس «سایر»اند
        other_top = await asyncio.to_thread(_top_level_usage, volume_root, (prod_dir, img_dir))
        root_bytes = products_bytes + images_bytes + other_top
    fs_total, fs_free = await asyncio.to_thread(_disk_usage, volume_root)

    files_used = max(root_bytes, products_bytes + images_bytes)
    quota_i = int(quota_bytes)
    report = {
        "at": now_ts(),
        "quota_mb": quota,
        "quota_bytes": quota_i,
        "db_bytes": db_bytes,
        "db_remaining_bytes": max(quota_i - int(db_bytes), 0) if db_bytes is not None else None,
        "files_used_bytes": files_used,
        "files_remaining_bytes": max(quota_i - files_used, 0),
        "products_bytes": products_bytes, "products_count": products_count,
        "images_bytes": images_bytes, "images_count": images_count,
        "archives_bytes": archives_bytes, "archives_count": archives_count,
        "other_bytes": max(files_used - products_bytes - images_bytes, 0),
        "volume_root": str(volume_root),
        "fs_total_bytes": fs_total, "fs_free_bytes": fs_free,
        "tables": table_counts,
    }
    return report


async def run_retention_once(now: int | None = None) -> dict:
    now = now_ts() if now is None else int(now)
    enabled = os.getenv("RETENTION_ENABLED", "").strip() == "1"
    summary: dict = {"enabled": enabled}

    fsm_cutoff = now - _env_int("RETENTION_FSM_DAYS", 30) * DAY
    summary["fsm_pruned"] = await prune_stale_fsm_states(fsm_cutoff)

    # ai_usage: فقط سهمیه/سقفِ روز جاری + چک فاصله‌ی بین‌نیمه‌شبی لازم است؛ حداقل ۲ روز نگه دار.
    ai_keep_days = max(2, _env_int("RETENTION_AI_USAGE_DAYS", 2))
    ai_cutoff_day = to_local(now).toordinal() - ai_keep_days + 1
    summary["ai_usage_pruned"] = await prune_stale_ai_usage(ai_cutoff_day)

    # analytics_events: رویداد قیف فروش فقط برای گزارش ۷روزه و ضدتکرار پیگیری‌ها لازم است؛
    # نگه‌داشتن طولانی‌تر یعنی دیتابیس و بک‌آپ بزرگ‌تر روی پلن ۵۰۰MB. همیشه فعال (غیرمالی).
    analytics_keep_days = max(7, _env_int("RETENTION_ANALYTICS_DAYS", 60))
    summary["analytics_pruned"] = await prune_stale_analytics_events(now - analytics_keep_days * DAY)

    expired_cutoff = now - _env_int("RETENTION_EXPIRED_DAYS", 90) * DAY
    events_cutoff = now - _env_int("RETENTION_EVENTS_DAYS", 365) * DAY
    if enabled:
        summary["events"] = await archive_invoice_events(events_cutoff, now=now)
        summary["expired"] = await prune_expired_invoices(expired_cutoff, now=now)
    else:
        async with get_session() as s:
            summary["expired_candidates"] = (await s.execute(
                select(func.count()).select_from(_expired_candidates_stmt(expired_cutoff).subquery())
            )).scalar_one()
            summary["old_events"] = (await s.execute(
                select(func.count(InvoiceEvent.id)).where(InvoiceEvent.at < events_cutoff)
            )).scalar_one()
        log.info("retention dry-run (RETENTION_ENABLED!=1): expired_candidates=%s old_events=%s",
                 summary["expired_candidates"], summary["old_events"])

    summary["growth"] = await growth_report()
    return summary


async def run_retention_loop() -> None:
    first_delay = _env_int("RETENTION_FIRST_DELAY_SECONDS", 3600)
    interval = max(300, _env_int("RETENTION_INTERVAL_SECONDS", DAY))
    log.info("retention loop starting (first run in %ss, then every %ss)", first_delay, interval)
    try:
        await asyncio.sleep(first_delay)
        while True:
            try:
                await run_retention_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - نگهداری نباید پروسه را بخوابد؛ دور بعد تکرار می‌شود
                log.exception("retention cycle failed")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        raise


# ---------- پیگیری ۲۴ ساعته‌ی خریدار (پس از تحویل موفق) ----------

FOLLOWUP_AFTER_SECONDS = 86_400        # یک روز بعد از تحویل
FOLLOWUP_WINDOW_DAYS = 7               # خریدهای قدیمی‌تر از این دیگر پیام نمی‌گیرند (ضد اسپم)
FOLLOWUP_BATCH = 50


def _followup_keyboard(invoice_id: int):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ راضی بودم", callback_data=f"fb:up:{invoice_id}"),
         InlineKeyboardButton(text="⚠️ مشکل داشتم", callback_data=f"fb:down:{invoice_id}")],
        [InlineKeyboardButton(text="📥 دریافت دوباره فایل", callback_data=f"redl:{invoice_id}")],
    ])


async def send_due_followups(bot, now: int | None = None) -> dict:
    """پیام پیگیری برای خریدهایی که تحویل شده‌اند و ~۲۴ ساعت از تحویلشان گذشته است.

    هر فاکتور حداکثر یک بار (رویداد analytics از نوع follow_up_sent): بلاک‌کردن بات
    (TelegramForbiddenError) هم رویداد می‌گیرد تا هرگز دوباره تلاش نشود؛ خطای گذرای
    شبکه رویداد نمی‌گیرد و تیک بعدی دوباره تلاش می‌کند. پنجره ۷ روزه جلوی بمباران
    خریداران قدیمی بعد از روشن‌شدن این قابلیت را می‌گیرد.
    """
    from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError

    from database import AnalyticsEvent, Product

    now = now_ts() if now is None else int(now)
    due_before = now - FOLLOWUP_AFTER_SECONDS
    not_before = now - FOLLOWUP_WINDOW_DAYS * DAY
    async with get_session() as s:
        already = select(AnalyticsEvent.invoice_id).where(
            AnalyticsEvent.event_name.in_(["follow_up_sent", "follow_up_blocked"]),
            AnalyticsEvent.invoice_id.is_not(None))
        rows = list((await s.execute(
            select(Invoice).where(
                Invoice.status == "PAID",
                Invoice.delivered_at.is_not(None),
                Invoice.delivered_at <= due_before,
                Invoice.delivered_at >= not_before,
                Invoice.id.notin_(already),
            ).order_by(Invoice.delivered_at).limit(FOLLOWUP_BATCH)
        )).scalars().all())
        plan = [(inv.id, inv.user_id, inv.product_id) for inv in rows]
        names: dict[int, str] = {}
        product_ids = {pid for _, _, pid in plan if pid}
        if product_ids:
            for prod in (await s.execute(select(Product).where(Product.id.in_(product_ids)))).scalars().all():
                names[prod.id] = prod.name

    sent = blocked = failed = 0
    for inv_id, user_id, product_id in plan:
        name = names.get(product_id or 0, "محصول خریداری‌شده")
        text = (
            f"📦 حدود یک روز از خرید «{name}» گذشت؛ همه‌چیز درست کار کرد؟\n"
            "اگر فایل را باز نکرده‌اید، راهنمای داخل خودِ بسته را اول بخوانید. "
            "رضایتتان را با دکمه‌ها بگویید تا بدانیم کجا بهتر شویم."
        )
        try:
            await bot.send_message(chat_id=user_id, text=text,
                                   reply_markup=_followup_keyboard(inv_id))
        except TelegramForbiddenError:
            event_name, detail = "follow_up_blocked", "blocked"
            blocked += 1
        except TelegramAPIError:
            log.exception("follow-up send failed invoice=%s (will retry next tick)", inv_id)
            failed += 1
            continue
        except Exception:  # noqa: BLE001 - یک خریدار نباید بقیه‌ی صف را متوقف کند
            log.exception("follow-up send failed invoice=%s (will retry next tick)", inv_id)
            failed += 1
            continue
        else:
            event_name, detail = "follow_up_sent", ""
            sent += 1
        async with get_session() as s:
            s.add(AnalyticsEvent(user_id=user_id, event_name=event_name, product_id=product_id,
                                 invoice_id=inv_id, detail=detail, created_at=now))
            await s.commit()

    # پیگیری دوم ۷۲ ساعته: فقط اگر پیام ۲۴ ساعته حداقل یک ساعت پیش رفته، هنوز بازخوردی ثبت نشده
    # و خریدار بعد از تحویل تیکت باز نکرده باشد (کسی که مشکل داشته با پیام دوم اذیت نمی‌شود).
    due72_before = now - 3 * DAY
    async with get_session() as s:
        already72 = select(AnalyticsEvent.invoice_id).where(
            AnalyticsEvent.event_name.in_(["follow_up72_sent", "follow_up72_blocked"]),
            AnalyticsEvent.invoice_id.is_not(None))
        sent24_old = select(AnalyticsEvent.invoice_id).where(
            AnalyticsEvent.event_name == "follow_up_sent",
            AnalyticsEvent.invoice_id.is_not(None),
            AnalyticsEvent.created_at <= now - 3600)
        feedback_given = select(AnalyticsEvent.invoice_id).where(
            AnalyticsEvent.event_name.in_(["feedback_up", "feedback_down"]),
            AnalyticsEvent.invoice_id.is_not(None))
        ticketed = select(SupportTicket.id).where(
            SupportTicket.user_id == Invoice.user_id,
            SupportTicket.created_at >= Invoice.delivered_at)
        rows72 = list((await s.execute(
            select(Invoice).where(
                Invoice.status == "PAID",
                Invoice.delivered_at.is_not(None),
                Invoice.delivered_at <= due72_before,
                Invoice.delivered_at >= not_before,
                Invoice.id.in_(sent24_old),
                Invoice.id.notin_(already72),
                Invoice.id.notin_(feedback_given),
                ~ticketed.exists(),
            ).order_by(Invoice.delivered_at).limit(FOLLOWUP_BATCH)
        )).scalars().all())
        plan72 = [(inv.id, inv.user_id, inv.product_id) for inv in rows72]
        names72: dict[int, str] = {}
        pids72 = {pid for _, _, pid in plan72 if pid}
        if pids72:
            for prod in (await s.execute(select(Product).where(Product.id.in_(pids72)))).scalars().all():
                names72[prod.id] = prod.name

    sent72 = blocked72 = 0
    for inv_id, user_id, product_id in plan72:
        name = names72.get(product_id or 0, "محصول خریداری‌شده")
        text = (
            f"🌿 سه روز از دریافت «{name}» گذشت؛ امیدواریم همه‌چیز عالی پیش رفته باشد.\n"
            "اگر مایل باشید، نظر کوتاه‌تان را درباره کیفیت این فایل بنویسید؛ "
            "به خریداران بعدی در انتخاب بهتر کمک می‌کند."
        )
        try:
            await bot.send_message(chat_id=user_id, text=text,
                                   reply_markup=_followup72_keyboard(inv_id))
        except TelegramForbiddenError:
            event_name, detail = "follow_up72_blocked", "blocked"
            blocked72 += 1
        except TelegramAPIError:
            log.exception("72h follow-up send failed invoice=%s (will retry next tick)", inv_id)
            continue
        except Exception:  # noqa: BLE001
            log.exception("72h follow-up send failed invoice=%s (will retry next tick)", inv_id)
            continue
        else:
            event_name, detail = "follow_up72_sent", ""
            sent72 += 1
        async with get_session() as s:
            s.add(AnalyticsEvent(user_id=user_id, event_name=event_name, product_id=product_id,
                                 invoice_id=inv_id, detail=detail, created_at=now))
            await s.commit()
    return {"sent": sent, "blocked": blocked, "failed": failed, "due": len(plan),
            "sent72": sent72, "blocked72": blocked72, "due72": len(plan72)}


def _followup72_keyboard(invoice_id: int):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ راضی بودم", callback_data=f"fb:up:{invoice_id}"),
         InlineKeyboardButton(text="⚠️ مشکل داشتم", callback_data=f"fb:down:{invoice_id}")],
        [InlineKeyboardButton(text="✍️ نوشتن نظر کوتاه", callback_data=f"tm:{invoice_id}"),
         InlineKeyboardButton(text="📥 دریافت دوباره فایل", callback_data=f"redl:{invoice_id}")],
    ])


async def run_followup_loop(bot) -> None:
    """حلقه‌ی پیگیری: پیش‌فرض روشن (FOLLOWUP_ENABLED=0 خاموشش می‌کند)، هر ساعت یک دور."""
    if os.getenv("FOLLOWUP_ENABLED", "1").strip() == "0":
        log.info("follow-up loop disabled (FOLLOWUP_ENABLED=0)")
        return
    first_delay = _env_int("FOLLOWUP_FIRST_DELAY_SECONDS", 300)
    interval = max(300, _env_int("FOLLOWUP_INTERVAL_SECONDS", 3600))
    log.info("follow-up loop starting (first run in %ss, then every %ss)", first_delay, interval)
    try:
        await asyncio.sleep(first_delay)
        while True:
            try:
                result = await send_due_followups(bot)
                if result.get("due"):
                    log.info("follow-up cycle: %s", result)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - پیگیری نباید پروسه را بخوابد
                log.exception("follow-up cycle failed")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        raise
