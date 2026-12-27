"""پیام همگانی مالک (فاز C): صف کمپین، ارسال با سقف نرخ و opt-out خریدار.

تطبیق با کد واقعی (جدول users وجود ندارد):
- مخاطب «buyers» = کاربرانی که دست‌کم یک فاکتور PAID دارند (یا فقط خریداران همان محصول).
- مخاطب «all» = همه‌ی کاربرانی که تا حالا فاکتور یا رویداد analytics داشته‌اند.
- مالک و opt-outها همیشه از اسنپ‌شات گیرندگان حذف می‌شوند.
- هر گیرنده ردیف جدا دارد؛ ارسال موفق دوباره تکرار نمی‌شود و بعد از ری‌استارت از همان‌جا ادامه می‌یابد.
- Forbidden یعنی کاربر بات را بلاک کرده: BLOCKED ثبت و opt-out می‌شود (دیگر هرگز تلاش نمی‌شود).
- RetryAfter: مکث به‌اندازه‌ی retry_after و یک تلاش دوباره در همان tick.
- خطاهای دیگر: attempts زیاد می‌شود و تا MAX_ATTEMPTS در tickهای بعدی دوباره تلاش می‌شود.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from types import SimpleNamespace

from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select

from database import (
    AnalyticsEvent,
    BroadcastCampaign,
    BroadcastDelivery,
    MarketingOptOut,
    get_session,
)
from payments.models import Invoice

log = logging.getLogger(__name__)

BROADCAST_INTERVAL = 0.07  # ~۱۵ پیام در ثانیه؛ زیر سقف تلگرام برای چت‌های متفاوت می‌ماند
MAX_ATTEMPTS = 3
_COUNTER_FIELD = {
    "SENT": "sent_count",
    "BLOCKED": "blocked_count",
    "FAILED": "failed_count",
    "SKIPPED": "skipped_count",
}


def _now_ts(now: int | None = None) -> int:
    return int(time.time()) if now is None else int(now)


def _owner_id() -> int | None:
    raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return int(raw) if raw.isdigit() else None


def optout_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚫 عدم دریافت پیام‌های تبلیغاتی", callback_data="bcopt:1"),
    ]])


async def opt_out_user(user_id: int, now: int | None = None) -> None:
    """ثبت opt-out کاربر (idempotent)؛ کمپین‌های بعدی و ارسال جاری او را رد می‌کنند."""
    async with get_session() as s:
        exists = (await s.execute(
            select(MarketingOptOut.user_id).where(MarketingOptOut.user_id == int(user_id)).limit(1))).first()
        if exists is None:
            s.add(MarketingOptOut(user_id=int(user_id), created_at=_now_ts(now)))
        await s.commit()


async def audience_user_ids(audience: str = "buyers", product_id: int | None = None,
                            session=None) -> list[int]:
    """گیرندگان مجاز یک کمپین: بدون مالک، بدون opt-out، مرتب و یکتا."""

    async def _query(s) -> list[int]:
        if product_id is not None:
            stmt = (select(Invoice.user_id)
                    .where(Invoice.status == "PAID", Invoice.product_id == int(product_id)))
            ids = set((await s.execute(stmt)).scalars().all())
        elif audience == "all":
            ids = set((await s.execute(select(Invoice.user_id))).scalars().all())
            ids |= set((await s.execute(
                select(AnalyticsEvent.user_id).where(AnalyticsEvent.user_id.is_not(None)))).scalars().all())
        else:  # buyers
            ids = set((await s.execute(
                select(Invoice.user_id).where(Invoice.status == "PAID"))).scalars().all())
        optouts = set((await s.execute(select(MarketingOptOut.user_id))).scalars().all())
        ids -= optouts
        oid = _owner_id()
        if oid is not None:
            ids.discard(oid)
        ids.discard(None)
        return sorted(int(u) for u in ids)

    if session is not None:
        return await _query(session)
    async with get_session() as s:
        return await _query(s)


async def create_campaign(text: str, audience: str = "buyers", created_by: int = 0,
                          now: int | None = None, kind: str = "broadcast",
                          product_id: int | None = None) -> SimpleNamespace:
    """کمپین + اسنپ‌شات گیرنده‌ها را در صف می‌گذارد؛ ارسال را ورکر انجام می‌دهد."""
    clean = (text or "").strip()[:4000]
    if not clean:
        raise ValueError("متن پیام خالی است.")
    ts = _now_ts(now)
    async with get_session() as s:
        recipients = await audience_user_ids(audience, product_id, session=s)
        camp = BroadcastCampaign(
            kind=kind, audience=audience, text=clean, product_id=product_id,
            status="QUEUED", total_count=len(recipients),
            created_by=int(created_by or 0), created_at=ts)
        s.add(camp)
        await s.flush()
        camp_id = camp.id
        for uid in recipients:
            s.add(BroadcastDelivery(campaign_id=camp_id, user_id=uid, status="PENDING", attempts=0))
        await s.commit()
    return SimpleNamespace(id=camp_id, total_count=len(recipients), kind=kind, audience=audience)


async def _record(camp_id: int, delivery_id: int, *, status: str | None = None,
                  bump_attempt: bool = True, error: str | None = None,
                  user_id: int | None = None, optout: bool = False) -> None:
    async with get_session() as s:
        if optout and user_id is not None:
            exists = (await s.execute(
                select(MarketingOptOut.user_id).where(MarketingOptOut.user_id == int(user_id)).limit(1))).first()
            if exists is None:
                s.add(MarketingOptOut(user_id=int(user_id), created_at=_now_ts()))
        delivery = await s.get(BroadcastDelivery, delivery_id)
        if delivery is not None:
            if bump_attempt:
                delivery.attempts = int(delivery.attempts or 0) + 1
            if status is not None:
                delivery.status = status
            if error is not None:
                delivery.last_error = str(error)[:300]
            if status == "SENT":
                delivery.sent_at = _now_ts()
        if status in _COUNTER_FIELD:
            camp = await s.get(BroadcastCampaign, camp_id)
            if camp is not None:
                field = _COUNTER_FIELD[status]
                setattr(camp, field, int(getattr(camp, field) or 0) + 1)
        await s.commit()


async def _deliver(bot, camp_id: int, delivery_id: int, sleep) -> str:
    """ارسال یک ردیف؛ خروجی: sent | blocked | failed | skipped | pending (تلاش بعدی در tick بعد)."""
    async with get_session() as s:
        delivery = await s.get(BroadcastDelivery, delivery_id)
        camp = await s.get(BroadcastCampaign, camp_id)
        if delivery is None or camp is None:
            return "skipped"
        if delivery.status != "PENDING":
            return "skipped"
        user_id, text = int(delivery.user_id), camp.text
        opted = (await s.execute(
            select(MarketingOptOut.user_id).where(MarketingOptOut.user_id == user_id).limit(1))).first()
    if opted is not None:
        await _record(camp_id, delivery_id, status="SKIPPED", bump_attempt=False)
        return "skipped"
    kb = optout_keyboard()
    try:
        await bot.send_message(user_id, text, reply_markup=kb)
    except TelegramForbiddenError as exc:
        await _record(camp_id, delivery_id, status="BLOCKED", error=str(exc),
                      user_id=user_id, optout=True)
        return "blocked"
    except Exception as exc:  # noqa: BLE001 - خطای هر گیرنده کمپین را نمی‌خواباند
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            await sleep(max(0.0, min(float(retry_after), 60.0)))
            try:
                await bot.send_message(user_id, text, reply_markup=kb)
            except TelegramForbiddenError as exc2:
                await _record(camp_id, delivery_id, status="BLOCKED", error=str(exc2),
                              user_id=user_id, optout=True)
                return "blocked"
            except Exception as exc2:  # noqa: BLE001
                return await _fail(camp_id, delivery_id, exc2)
        else:
            return await _fail(camp_id, delivery_id, exc)
    await _record(camp_id, delivery_id, status="SENT")
    return "sent"


async def _fail(camp_id: int, delivery_id: int, exc: Exception) -> str:
    async with get_session() as s:
        delivery = await s.get(BroadcastDelivery, delivery_id)
        attempts = int(delivery.attempts or 0) + 1 if delivery is not None else MAX_ATTEMPTS
        final = attempts >= MAX_ATTEMPTS
    if final:
        await _record(camp_id, delivery_id, status="FAILED", error=str(exc))
        return "failed"
    await _record(camp_id, delivery_id, error=str(exc))  # PENDING می‌ماند؛ tick بعد دوباره تلاش
    return "pending"


async def _notify_owner(bot, snap: dict) -> None:
    oid = _owner_id()
    if oid is None:
        return
    try:
        await bot.send_message(
            oid,
            "📣 پیام همگانی تمام شد:\n"
            f"✅ ارسال موفق: {snap['sent_count']}\n"
            f"🚫 بلاک/عدم دسترسی: {snap['blocked_count']}\n"
            f"❌ ناموفق: {snap['failed_count']}\n"
            f"⏭ ردشده (عدم دریافت): {snap['skipped_count']}\n"
            f"👥 مجموع گیرنده‌ها: {snap['total_count']}")
    except Exception:  # noqa: BLE001 - خبر پایان فرعی است؛ نتیجه در دیتابیس ثبت شده
        log.warning("broadcast completion notify failed", exc_info=True)


async def process_campaigns(bot, now: int | None = None, *, max_per_tick: int = 300,
                            interval: float = BROADCAST_INTERVAL, notify_owner: bool = True,
                            sleep=asyncio.sleep) -> dict:
    """تا بودجه‌ی این tick کمپین‌های صف را جلو می‌برد؛ خروجی خلاصه‌ی شمارنده‌ها."""
    ts = _now_ts(now)
    summary = {"campaigns": 0, "sent": 0, "blocked": 0, "failed": 0, "skipped": 0}
    budget = int(max_per_tick)
    while budget > 0:
        async with get_session() as s:
            camp_id = (await s.execute(
                select(BroadcastCampaign.id)
                .where(BroadcastCampaign.status.in_(["QUEUED", "RUNNING"]))
                .order_by(BroadcastCampaign.id).limit(1))).scalar_one_or_none()
            if camp_id is not None:
                camp = await s.get(BroadcastCampaign, camp_id)
                if camp.status == "QUEUED":
                    camp.status = "RUNNING"
                    camp.started_at = ts
                    await s.commit()
        if camp_id is None:
            break
        attempted: set[int] = set()
        while budget > 0:
            async with get_session() as s:
                stmt = (select(BroadcastDelivery.id)
                        .where(BroadcastDelivery.campaign_id == camp_id,
                               BroadcastDelivery.status == "PENDING")
                        .order_by(BroadcastDelivery.id).limit(budget))
                ids = [int(i) for i in (await s.execute(stmt)).scalars().all()
                       if int(i) not in attempted]
            if not ids:
                break
            for did in ids:
                attempted.add(did)
                outcome = await _deliver(bot, camp_id, did, sleep)
                if outcome in ("sent", "blocked", "failed", "skipped"):
                    summary[outcome] += 1
                budget -= 1
                if budget > 0 and interval:
                    await sleep(float(interval))
                if budget <= 0:
                    break
        async with get_session() as s:
            remaining = int((await s.execute(
                select(func.count(BroadcastDelivery.id))
                .where(BroadcastDelivery.campaign_id == camp_id,
                       BroadcastDelivery.status == "PENDING"))).scalar_one())
            if remaining == 0:
                camp = await s.get(BroadcastCampaign, camp_id)
                camp.status = "DONE"
                camp.finished_at = ts
                snap = {"total_count": int(camp.total_count or 0),
                        "sent_count": int(camp.sent_count or 0),
                        "blocked_count": int(camp.blocked_count or 0),
                        "failed_count": int(camp.failed_count or 0),
                        "skipped_count": int(camp.skipped_count or 0)}
                await s.commit()
            else:
                snap = None
        if snap is None:
            break  # بودجه‌ی tick تمام شد؛ tick بعدی از همان‌جا ادامه می‌دهد
        summary["campaigns"] += 1
        if notify_owner:
            await _notify_owner(bot, snap)
    return summary


async def run_broadcast_loop(bot, poll_seconds: float = 5.0) -> None:
    """حلقه‌ی پس‌زمینه‌ی main: هر چند ثانیه صف کمپین‌ها را با سقف نرخ جلو می‌برد."""
    while True:
        try:
            await process_campaigns(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - حلقه نباید بمیرد؛ tick بعد دوباره تلاش می‌کند
            log.exception("broadcast tick failed")
        await asyncio.sleep(poll_seconds)
