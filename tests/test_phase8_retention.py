"""فاز ۸ نگهداری داده: آرشیو سرد InvoiceEvent، حذف EXPIRED کهنه، پاک‌سازی FSM، گزارش رشد."""
import gzip
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import retention
from database import AiUsage, FsmState
from payments.models import Invoice, InvoiceEvent, PaymentIssue
from retention import DAY
from timeutil import to_local

T = 2_000_000_000  # «امروزِ» ثابت برای تست‌های تابع‌مستقیم


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ph8.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.init_db()
    yield factory
    await engine.dispose()


async def _invoice(db, *, status: str, expires_at: int, events_at: list[int]) -> int:
    async with db() as s:
        inv = Invoice(user_id=777008, product_id=None, network="bsc", token="USDT",
                      deposit_address="0x" + "3" * 40, expected_micro=999_000, status=status,
                      created_at=expires_at - 100, expires_at=expires_at)
        s.add(inv)
        await s.flush()
        for i, at in enumerate(events_at):
            s.add(InvoiceEvent(invoice_id=inv.id, at=at, kind="CREATED", detail=f"ev{i}"))
        await s.commit()
        return inv.id


async def _count(db, model) -> int:
    async with db() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def test_expired_prune_archives_events_then_deletes_invoice(db, tmp_path):
    arch = tmp_path / "arch"
    old_exp = await _invoice(db, status="EXPIRED", expires_at=T - 100 * DAY,
                             events_at=[T - 100 * DAY + 10, T - 100 * DAY + 20])
    recent_exp = await _invoice(db, status="EXPIRED", expires_at=T - 10 * DAY,
                                events_at=[T - 10 * DAY])
    paid_old = await _invoice(db, status="PAID", expires_at=T - 100 * DAY,
                              events_at=[T - 100 * DAY])
    pending_old = await _invoice(db, status="PENDING", expires_at=T - 100 * DAY,
                                 events_at=[T - 100 * DAY])

    res = await retention.prune_expired_invoices(T - 90 * DAY, archive_dir=arch, now=T)

    assert res["invoices"] == 1 and res["events_archived"] == 2
    async with db() as s:
        remaining = set((await s.execute(select(Invoice.id))).scalars().all())
        orphan_events = (await s.execute(
            select(func.count()).select_from(InvoiceEvent)
            .where(InvoiceEvent.invoice_id == old_exp))).scalar_one()
    assert remaining == {recent_exp, paid_old, pending_old}
    assert orphan_events == 0

    path = Path(res["path"])
    assert path is not None and path.exists()
    lines = gzip.open(path, "rt", encoding="utf-8").read().splitlines()
    assert len(lines) == 2
    assert all(json.loads(x)["invoice_id"] == old_exp for x in lines)
    manifest = json.loads((arch / f"{path.name}.manifest.json").read_text(encoding="utf-8"))
    assert manifest["count"] == 2
    assert manifest["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


async def test_expired_with_open_issue_is_skipped(db, tmp_path):
    inv_id = await _invoice(db, status="EXPIRED", expires_at=T - 100 * DAY,
                            events_at=[T - 100 * DAY])
    async with db() as s:
        s.add(PaymentIssue(tracking_code="TRK1", user_id=777008, invoice_id=inv_id,
                           reason="other", detail="help", created_at=T - 100 * DAY))
        await s.commit()

    res = await retention.prune_expired_invoices(T - 90 * DAY, archive_dir=tmp_path / "a", now=T)
    assert res["invoices"] == 0
    assert await _count(db, Invoice) == 1
    assert await _count(db, InvoiceEvent) == 1


async def test_archive_events_only_old_ones(db, tmp_path):
    inv_id = await _invoice(db, status="PAID", expires_at=T - 400 * DAY,
                            events_at=[T - 400 * DAY, T - 10 * DAY])
    res = await retention.archive_invoice_events(T - 365 * DAY, archive_dir=tmp_path / "a", now=T)
    assert res["exported"] == 1 and res["deleted"] == 1
    assert await _count(db, Invoice) == 1                       # فاکتور می‌ماند
    async with db() as s:
        left = (await s.execute(select(InvoiceEvent.at))).scalars().all()
    assert left == [T - 10 * DAY]


async def test_export_failure_deletes_nothing(db, tmp_path):
    await _invoice(db, status="PAID", expires_at=T - 400 * DAY, events_at=[T - 400 * DAY])
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")                   # پوشه نیست ← صادرات می‌ترکد
    with pytest.raises(OSError):
        await retention.archive_invoice_events(T - 365 * DAY, archive_dir=blocker, now=T)
    assert await _count(db, InvoiceEvent) == 1                  # هیچ حذفی رخ نداد


async def test_fsm_prune_removes_only_stale(db):
    async with db() as s:
        s.add_all([
            FsmState(bot_id=1, chat_id=1, user_id=1, state="x", data="{}", updated_at=T - 40 * DAY),
            FsmState(bot_id=1, chat_id=2, user_id=1, state="y", data="{}", updated_at=T - 1 * DAY),
        ])
        await s.commit()
    assert await retention.prune_stale_fsm_states(T - 30 * DAY) == 1
    assert await _count(db, FsmState) == 1


async def test_ai_usage_prune_keeps_today_and_yesterday_in_batches(db):
    today = to_local(T).toordinal()
    stale_count = retention.BATCH + 5  # بیش از یک بچ ← حلقه‌ی حذف دسته‌ای باید همه را بردارد
    async with db() as s:
        s.add_all([AiUsage(user_id=900_000 + i, day=today - 10, calls=1) for i in range(stale_count)])
        s.add_all([
            AiUsage(user_id=1, day=today - 2, calls=1),   # مرز: حذف می‌شود (قبل از cutoff)
            AiUsage(user_id=1, day=today - 1, calls=1),   # دیروز: می‌ماند (چک فاصله‌ی بین‌نیمه‌شبی)
            AiUsage(user_id=1, day=today, calls=1),       # امروز: می‌ماند (سهمیه/بودجه)
        ])
        await s.commit()

    assert await retention.prune_stale_ai_usage(today - 1) == stale_count + 1
    async with db() as s:
        days = set((await s.execute(select(AiUsage.day))).scalars().all())
    assert days == {today - 1, today}


async def test_run_once_prunes_ai_usage_even_when_financial_disabled(db, monkeypatch):
    from timeutil import now_ts

    now = now_ts()
    today = to_local(now).toordinal()
    await _invoice(db, status="EXPIRED", expires_at=now - 100 * DAY, events_at=[now - 100 * DAY])
    async with db() as s:
        s.add_all([
            AiUsage(user_id=1, day=today - 10, calls=1),
            AiUsage(user_id=1, day=today - 2, calls=1),
            AiUsage(user_id=1, day=today - 1, calls=1),
            AiUsage(user_id=1, day=today, calls=1),
        ])
        await s.commit()
    monkeypatch.delenv("RETENTION_ENABLED", raising=False)
    monkeypatch.setenv("RETENTION_AI_USAGE_DAYS", "0")  # زیر حداقل ۲ clamp می‌شود

    summary = await retention.run_retention_once(now=now)

    assert summary["enabled"] is False
    assert summary["ai_usage_pruned"] == 2
    assert await _count(db, Invoice) == 1  # مالی در dry-run دست‌نخورده می‌ماند
    async with db() as s:
        days = set((await s.execute(select(AiUsage.day))).scalars().all())
    assert days == {today - 1, today}


async def test_growth_report_counts_and_size(db):
    await _invoice(db, status="PAID", expires_at=T, events_at=[T, T])
    report = await retention.growth_report()
    assert report["tables"]["invoices"] == 1
    assert report["tables"]["invoice_events"] == 2
    assert report["tables"]["fsm_states"] == 0
    assert isinstance(report["total_bytes"], int) and report["total_bytes"] > 0


async def test_run_once_disabled_is_dry_then_enabled_prunes(db, tmp_path, monkeypatch):
    from timeutil import now_ts

    now = now_ts()
    inv_id = await _invoice(db, status="EXPIRED", expires_at=now - 100 * DAY,
                            events_at=[now - 100 * DAY])
    async with db() as s:
        s.add(FsmState(bot_id=1, chat_id=1, user_id=9, state="x", data="{}", updated_at=now - 40 * DAY))
        await s.commit()
    monkeypatch.setenv("RETENTION_ARCHIVE_DIR", str(tmp_path / "arch"))
    monkeypatch.delenv("RETENTION_ENABLED", raising=False)

    summary = await retention.run_retention_once(now=now)
    assert summary["enabled"] is False
    assert summary["expired_candidates"] == 1
    assert summary["fsm_pruned"] == 1                            # FSM همیشه پاک می‌شود
    assert await _count(db, Invoice) == 1                        # مالی: فقط شمارش

    monkeypatch.setenv("RETENTION_ENABLED", "1")
    summary = await retention.run_retention_once(now=now)
    assert summary["enabled"] is True
    assert summary["expired"]["invoices"] == 1
    assert await _count(db, Invoice) == 0
    assert await _count(db, InvoiceEvent) == 0
