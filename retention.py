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
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, select

from database import AiUsage, Base, FsmState, get_session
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
