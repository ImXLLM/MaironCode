"""سرویس پرداخت USDT: ساخت صورتحساب، تأیید با هش تراکنش، تسویه با تأییدها، انقضا.

  create_invoice    → PENDING؛ مبلغ = قیمت − جیتر کوچک (کمتر از ۰٫۰۱ USDT)
  verify_tx_hash    → خریدار هش تراکنش خودش را می‌دهد. همان تراکنش از نظر وضعیت موفق،
                      گیرنده، قرارداد توکن، مبلغ دقیق، زمان داخل مهلت و استفاده‌نشدن بررسی
                      می‌شود؛ اگر همه درست بود → DETECTED. هیچ حدس زدنی از روی مبلغ نیست.
  settle_tick      → وقتی تأییدها به حد شبکه رسید → PAID؛ مهلت تمام شد → EXPIRED.
"""
from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import func, select

from database import AnalyticsEvent, get_session
from payments.models import ConsumedTransfer, Coupon, CouponRedemption, Invoice, PaymentIssue, ScanState
from payments.networks import Network
from payments.rpc import RpcClient, RpcUnavailable
from payments.timeline import record_event
from payments.usdt import (
    PaymentError,
    decode_transfer_log,
    format_micro,
    jitter_from_random,
    normalize_address,
    raw_to_micro,
)
from timeutil import now_ts

log = logging.getLogger("payments.service")
INVOICE_TTL_SECS = 1800       # ۳۰ دقیقه
UNDERPAID_REVIEW_SECS = 86_400  # مهلت بررسی دستی پرداخت ناقص توسط مالک؛ بعد از آن مالک یادآوری می‌گیرد (فاکتور خودکار رد نمی‌شود)
MAX_OPEN_INVOICES_PER_USER = 3  # سقف فاکتور PENDING برای هر کاربر؛ جلوی تمام شدن فضای مبلغ‌ها را می‌گیرد
CLOCK_SKEW_SECS = 60          # تحمل اختلاف ساعت بین بلاک و سرور
TX_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")  # fullmatch لازم است؛ $ با خط جدید انتهایی هم تطبیق می‌دهد


def _now() -> int:
    return now_ts()


async def new_tracking_code(s) -> str:
    """کد پیگیری یکتا مثل PG3FA91C02 (۸ کاراکتر هگز)، که در فاکتور یا گزارش مشکل استفاده نشده باشد."""
    for _ in range(10):
        code = "PG" + secrets.token_hex(4).upper()
        taken = (await s.execute(select(Invoice.id).where(Invoice.tracking_code == code))).first()
        if taken is None:
            return code
    raise PaymentError("ساخت کد پیگیری انجام نشد، دوباره تلاش کنید")


COUPON_FLOOR_MICRO = 500_000  # مبلغ پس از تخفیف هرگز زیر ۰٫۵ USDT نمی‌رود (امنیت مبلغ یکتا)

async def create_invoice(
    user_id: int,
    base_micro: int,
    net: Network,
    token,
    product_id: int | None = None,
    ttl: int = INVOICE_TTL_SECS,
    now: int | None = None,
    rand: Callable[[], int] = lambda: secrets.randbits(32),
    coupon_id: int | None = None,
    discount_micro: int | None = None,
) -> Invoice:
    if base_micro <= 0:
        raise PaymentError("قیمت باید مثبت باشد")
    deposit = normalize_address(net.deposit_address)
    now = _now() if now is None else now

    async with get_session() as s:
        open_mine = (await s.execute(
            select(func.count(Invoice.id)).where(
                Invoice.user_id == user_id, Invoice.status == "PENDING"))).scalar_one()
        if open_mine >= MAX_OPEN_INVOICES_PER_USER:
            raise PaymentError(
                f"شما {MAX_OPEN_INVOICES_PER_USER} صورتحساب باز دارید. "
                "ابتدا یکی را پرداخت کنید یا منقضی شود، سپس دوباره تلاش کنید."
            )
        taken = set((await s.execute(
            select(Invoice.expected_micro).where(
                Invoice.network == net.key,
                Invoice.token == token.symbol,
                Invoice.deposit_address == deposit,
                Invoice.status == "PENDING",
            )
        )).scalars().all())

        for attempt in range(50):
            expected = base_micro - jitter_from_random(rand())   # کمی کمتر از قیمت
            if expected > 0 and expected not in taken:
                if attempt >= 20:   # فضای مبلغ یکتا دارد پر می‌شود (ظرفیت: payments/usdt.py)
                    log.warning("invoice amount collisions: %d before a free amount (base_micro=%s)",
                                attempt, base_micro)
                break
        else:
            raise PaymentError("جای خالی برای مبلغ پیدا نشد، دوباره تلاش کنید")

        inv = Invoice(
            user_id=user_id,
            product_id=product_id,
            network=net.key,
            token=token.symbol,
            deposit_address=deposit,
            expected_micro=expected,
            status="PENDING",
            created_at=now,
            expires_at=now + ttl,
            tracking_code=await new_tracking_code(s),
            coupon_id=coupon_id,
            discount_micro=discount_micro,
        )
        s.add(inv)
        await s.flush()
        record_event(s, inv.id, "CREATED", f"مبلغ {format_micro(expected)} {token.symbol}", now)
        return inv


def coupon_discount_micro(base_micro: int, coupon: Coupon) -> int:
    """مبلغ تخفیف (میکرو) روی قیمت پایه، قبل از جیتر. درصد صحیح، کف صفر و سقف خودِ قیمت."""
    if coupon.discount_type == "PERCENT":
        disc = int(base_micro) * int(coupon.discount_value) // 100
    else:  # FIXED: مقدار ثابت میکرو-USDT
        disc = int(coupon.discount_value)
    return max(0, min(int(base_micro), disc))


async def validate_coupon(code: str, user_id: int, base_micro: int, now: int | None = None) -> Coupon:
    """اعتبارسنجی کد تخفیفِ خریدار؛ خطاها پیام فارسی آماده نمایش به خریدارند.

    سهمیه روی PENDING نمی‌سوزد: ظرفیت با «مصرف قطعی PAID + فاکتورهای بازِ آن کوپن» سنجیده می‌شود
    و هر کاربر برای هر کوپن فقط یک خرید PAID دارد. ثبت مصرف قطعی در redeem_coupon (گذار به PAID).
    """
    norm = (code or "").strip().upper()
    if not norm:
        raise PaymentError("کد تخفیف را وارد کنید.")
    ts = _now() if now is None else int(now)
    async with get_session() as s:
        coupon = (await s.execute(select(Coupon).where(Coupon.code == norm))).scalars().first()
        if coupon is None or not coupon.is_active:
            raise PaymentError("این کد تخفیف معتبر نیست.")
        if coupon.expires_at is not None and int(coupon.expires_at) < ts:
            raise PaymentError("مهلت این کد تخفیف تمام شده است.")
        used_by_me = (await s.execute(
            select(CouponRedemption.id).where(
                CouponRedemption.coupon_id == coupon.id,
                CouponRedemption.user_id == user_id).limit(1))).first()
        if used_by_me is not None:
            raise PaymentError("قبلاً از این کد تخفیف استفاده کرده‌اید.")
        if coupon.max_uses is not None:
            pending_stmt = (
                select(func.count(Invoice.id))
                .where(
                    Invoice.coupon_id == coupon.id,
                    Invoice.status.in_(["PENDING", "DETECTED", "UNDERPAID"]),
                )
            )
            pending = int((await s.execute(pending_stmt)).scalar_one())
            if int(coupon.used_count or 0) + pending >= int(coupon.max_uses):
                raise PaymentError("ظرفیت این کد تخفیف تکمیل شده است.")
        disc = coupon_discount_micro(int(base_micro), coupon)
        if int(base_micro) - disc < COUPON_FLOOR_MICRO:
            raise PaymentError("مبلغ پس از تخفیف کمتر از حد نصاب است (حداقل ۰٫۵ USDT)؛ با این کد فاکتور صادر نمی‌شود.")
        return coupon


async def redeem_coupon(s, inv: Invoice, now: int) -> None:
    """ثبت مصرف قطعی کوپن روی نشست جاری؛ فقط در گذار به PAID صدا زده می‌شود (idempotent)."""
    if not getattr(inv, "coupon_id", None):
        return
    exists = (await s.execute(
        select(CouponRedemption.id).where(CouponRedemption.invoice_id == inv.id).limit(1))).first()
    if exists is not None:
        return
    coupon = await s.get(Coupon, inv.coupon_id)
    s.add(CouponRedemption(coupon_id=inv.coupon_id, user_id=inv.user_id,
                           invoice_id=inv.id, created_at=now))
    if coupon is not None:
        coupon.used_count = int(coupon.used_count or 0) + 1
    s.add(AnalyticsEvent(user_id=inv.user_id, event_name="coupon_redeemed",
                         product_id=inv.product_id, invoice_id=inv.id,
                         detail=(coupon.code if coupon else ""), created_at=now))


@dataclass
class VerifyOutcome:
    """نتیجه‌ی بررسی هش: «detected» یعنی ثبت شد؛ «pending» یعنی هنوز در شبکه پیدا نشد."""
    state: str
    message: str
    confirmations: int | None = None
    required_confirmations: int | None = None


async def verify_tx_hash(
    user_id: int,
    invoice_id: int,
    tx_hash: str,
    nets: dict[str, Network],
    rpc_factory: Callable[[str], RpcClient] = RpcClient,
    now: int | None = None,
) -> VerifyOutcome:
    """هش تراکنشی که خریدار فرستاده را دقیقاً بررسی می‌کند."""
    tx = (tx_hash or "").strip().lower()
    if not TX_HASH_RE.fullmatch(tx):
        raise PaymentError("هش نامعتبر است. هش باید ۶۶ کاراکتر و با 0x شروع شود.")

    async with get_session() as s:
        inv = await s.get(Invoice, invoice_id)
    if inv is None:
        raise PaymentError("صورتحساب پیدا نشد.")
    if inv.user_id != user_id:
        raise PaymentError("این صورتحساب مال شما نیست.")
    if inv.status == "DETECTED" and inv.tx_hash == tx:
        return VerifyOutcome("detected", "این هش قبلاً ثبت شده و در انتظار تأیید شبکه است.")
    if inv.status not in ("PENDING", "EXPIRED", "UNDERPAID"):
        raise PaymentError("این صورتحساب دیگر قابل پرداخت نیست.")

    net = nets.get(inv.network)
    if net is None:
        raise PaymentError("شبکه‌ی این صورتحساب فعال نیست.")
    token = next((t for t in net.tokens if t.symbol == inv.token), None)
    if token is None:
        raise PaymentError("توکن این صورتحساب فعال نیست.")
    deposit = normalize_address(net.deposit_address)

    if inv.status == "UNDERPAID":
        # پرداخت ناقص قبلاً ثبت و برای بررسی دستی مالک قفل شده؛ هش تازه روی آن پذیرفته نمی‌شود.
        if inv.tx_hash != tx:
            raise PaymentError("این صورتحساب در انتظار بررسی پرداخت قبلی است و هش تازه‌ای برای آن ثبت نمی‌شود. برای پیگیری با پشتیبانی در تماس باشید.")
        async with get_session() as s:
            consumed = (await s.execute(
                select(ConsumedTransfer).where(
                    ConsumedTransfer.invoice_id == invoice_id, ConsumedTransfer.tx_hash == tx)
            )).scalars().first()
        received = raw_to_micro(int(consumed.amount_raw), token.decimals) if consumed else None
        msg = _underpaid_message(inv, received, net) if received is not None else (
            "پرداخت ناقص شما قبلاً ثبت شده و در انتظار بررسی مالک است.")
        return VerifyOutcome("underpaid", msg, required_confirmations=int(net.confirmations))

    rpc = rpc_factory(net.rpc_urls)
    try:
        cid = await rpc.chain_id()
        if cid != net.chain_id:
            raise PaymentError(f"RPC با chainId={cid} پاسخ می‌دهد، ولی شبکه {net.chain_id} است.")

        receipt = await rpc.get_receipt(tx)
        if receipt is None:
            return VerifyOutcome("pending", "این تراکنش هنوز در شبکه پیدا نشد. چند دقیقه بعد دوباره هش را بفرستید.")
        if receipt.get("status") != "0x1":
            raise PaymentError("این تراکنش در شبکه ناموفق (revert) بوده و پرداختی انجام نشده.")

        block = int(receipt["blockNumber"], 16)
        ts = await rpc.get_block_timestamp(block)
        if not (inv.created_at - CLOCK_SKEW_SECS <= ts <= inv.expires_at + CLOCK_SKEW_SECS):
            raise PaymentError("زمان این تراکنش با این صورتحساب نمی‌خواند (قبل از ساخت یا بعد از مهلت).")

        matches = []
        seen_amounts = []
        seen_micros: list[int] = []
        seen_logs: list[tuple[int, int, int]] = []  # (micro, log_index, raw) برای مسیر پرداخت ناقص
        for log in receipt.get("logs", []):
            if str(log.get("address", "")).lower() != token.address.lower():
                continue
            try:
                to_addr, raw = decode_transfer_log(log["topics"], log["data"])
            except (PaymentError, KeyError, ValueError):
                continue
            if to_addr != deposit:
                continue
            micro = raw_to_micro(raw, token.decimals)
            seen_amounts.append(format_micro(micro) if micro is not None else str(raw))
            if micro is not None:
                seen_micros.append(micro)
                seen_logs.append((micro, int(log["logIndex"], 16), raw))
            if micro == inv.expected_micro:
                matches.append((int(log["logIndex"], 16), raw))
        confirmations: int | None = None
        if matches or seen_logs:
            try:
                tip = await rpc.block_number()
                confirmations = max(1, tip - block + 1)
            except Exception:  # noqa: BLE001 - شمارش تأیید فقط نمایش است؛ تشخیص نباید به آن وابسته شود
                confirmations = None
    except RpcUnavailable:
        return VerifyOutcome("pending", "شبکه‌ی پرداخت موقتاً در دسترس نیست. چند دقیقه بعد دوباره هش را بفرستید.")
    finally:
        await rpc.aclose()

    if not seen_amounts:
        raise PaymentError(f"این تراکنش پرداخت {inv.token} به آدرس فروشگاه ندارد.")
    if not matches:
        if seen_logs and max(seen_micros) < inv.expected_micro:
            # پرداخت ناقص: پول واقعاً رسیده ولی کمتر از مبلغ فاکتور است (معمولاً کارمزد صرافی).
            # مسیر دستی امن: تراکنش همین‌جا مصرف می‌شود تا جای دیگری خرج نشود، فاکتور UNDERPAID
            # می‌شود و مالک بعد از تأیید کامل شبکه دستی تأیید/رد می‌کند. هیچ حدس زدنی از روی مبلغ نیست:
            # بهترین لاگ رسیده (بیشترین مبلغ) صریحاً ثبت می‌شود.
            received, best_log_index, best_raw = max(seen_logs, key=lambda item: item[0])
            return await _register_underpaid(
                inv=inv, net=net, token=token, deposit=deposit, tx=tx, block=block,
                received=received, log_index=best_log_index, raw=best_raw,
                confirmations=confirmations, now=now,
            )
        raise PaymentError(
            f"مبلغ تراکنش {', '.join(seen_amounts)} {inv.token} است، "
            f"ولی باید دقیقاً {format_micro(inv.expected_micro)} {inv.token} باشد. "
            "پرداخت با مبلغ اشتباه تأیید نمی‌شود."
        )

    async with get_session() as s:
        # اولین لاگ مطابق مبلغ که هنوز مصرف نشده؛ اگر تراکنش چند لاگ هم‌مبلغ داشته باشد، هیچ‌کدام گم نمی‌شود
        chosen = None
        for log_index, raw in matches:
            if await s.get(ConsumedTransfer, (net.chain_id, tx, log_index)) is None:
                chosen = (log_index, raw)
                break
        if chosen is None:
            raise PaymentError("این تراکنش قبلاً برای صورتحساب دیگری استفاده شده.")
        log_index, raw = chosen
        fresh = await s.get(Invoice, invoice_id)
        if fresh is None or fresh.status not in ("PENDING", "EXPIRED"):
            raise PaymentError("این صورتحساب دیگر قابل پرداخت نیست.")
        fresh.status = "DETECTED"
        fresh.tx_hash = tx
        fresh.block_number = block
        record_event(s, invoice_id, "DETECTED", tx)
        s.add(ConsumedTransfer(
            chain_id=net.chain_id, tx_hash=tx, log_index=log_index, token=token.symbol,
            to_address=deposit, amount_raw=str(raw), block_number=block, invoice_id=invoice_id,
        ))
    if confirmations is not None:
        detected_msg = (
            f"✅ تراکنش دریافت شد؛ {confirmations} از {net.confirmations} تأیید شبکه رسیده است. "
            "بعد از تأیید نهایی، فایل برایتان ارسال می‌شود."
        )
    else:
        detected_msg = "✅ تراکنش شما دریافت شد و در انتظار تأیید شبکه است. بعد از تأیید، فایل برایتان ارسال می‌شود."
    return VerifyOutcome("detected", detected_msg, confirmations=confirmations,
                         required_confirmations=int(net.confirmations))


def _underpaid_message(inv: Invoice, received_micro: int, net: Network) -> str:
    """پیام خریدار برای پرداخت ناقص ثبت‌شده؛ مبلغ‌ها دقیق و بدون وعده‌ی برگشت وجه."""
    shortfall = inv.expected_micro - received_micro
    return (
        "⚠️ مبلغ دریافتی کمتر از مبلغ فاکتور است\n\n"
        f"▫️ مبلغ فاکتور: {format_micro(inv.expected_micro)} {inv.token}\n"
        f"▫️ مبلغ رسیده: {format_micro(received_micro)} {inv.token}\n"
        f"▫️ کسری: {format_micro(shortfall)} {inv.token}\n\n"
        "این اتفاق معمولاً به دلیل کسر خودکار کارمزد توسط صرافی مبدأ رخ می‌دهد.\n"
        "نگران نباشید؛ تراکنش شما ثبت شد و برای تصمیم‌گیری به مدیریت ارسال می‌شود. "
        "نیازی به واریز دوباره نیست و نتیجه همین‌جا به شما اعلام خواهد شد.\n"
        f"🔖 کد پیگیری: {inv.tracking_code or '—'}"
    )


async def _issue_tracking_code(s) -> str:
    """کد پیگیری یکتا برای PaymentIssue؛ هم در فاکتورها و هم در مشکل‌های قبلی تکرار نمی‌شود."""
    for _ in range(10):
        code = "PG" + secrets.token_hex(4).upper()
        if (await s.execute(select(Invoice.id).where(Invoice.tracking_code == code))).first() is not None:
            continue
        if (await s.execute(select(PaymentIssue.id).where(PaymentIssue.tracking_code == code))).first() is not None:
            continue
        return code
    raise PaymentError("ساخت کد پیگیری انجام نشد، دوباره تلاش کنید")


async def _register_underpaid(*, inv: Invoice, net: Network, token, deposit: str, tx: str, block: int,
                              received: int, log_index: int, raw: int,
                              confirmations: int | None, now: int | None) -> VerifyOutcome:
    """ثبت پرداخت ناقص: مصرف تراکنش + وضعیت UNDERPAID + رکورد PaymentIssue، همه در یک تراکنش."""
    shortfall = inv.expected_micro - received
    now_int = _now() if now is None else int(now)
    async with get_session() as s:
        if await s.get(ConsumedTransfer, (net.chain_id, tx, log_index)) is not None:
            # تراکنش جای دیگری مصرف شده؛ مسیر دستی مجاز نیست.
            raise PaymentError(
                f"مبلغ دریافتی روی شبکه {format_micro(received)} {inv.token} است، "
                f"ولی مبلغ صورتحساب دقیقاً {format_micro(inv.expected_micro)} {inv.token} است؛ "
                f"حدود {format_micro(shortfall)} {inv.token} کسری دارد. "
                f"برای بررسی واریز انجام‌شده با کد پیگیری {inv.tracking_code or '—'} به پشتیبانی پیام دهید."
            )
        fresh = await s.get(Invoice, inv.id)
        if fresh is None or fresh.status not in ("PENDING", "EXPIRED"):
            raise PaymentError("این صورتحساب دیگر قابل پرداخت نیست.")
        fresh.status = "UNDERPAID"
        fresh.tx_hash = tx
        fresh.block_number = block
        fresh.underpaid_expires_at = now_int + UNDERPAID_REVIEW_SECS
        s.add(ConsumedTransfer(
            chain_id=net.chain_id, tx_hash=tx, log_index=log_index, token=token.symbol,
            to_address=deposit, amount_raw=str(raw), block_number=block, invoice_id=inv.id,
        ))
        code = await _issue_tracking_code(s)
        s.add(PaymentIssue(
            tracking_code=code, user_id=inv.user_id, invoice_id=inv.id, tx_hash=tx,
            reason="UNDERPAID", status="OPEN", created_at=now_int,
            detail=(f"expected_micro={inv.expected_micro} received_micro={received} "
                    f"shortfall_micro={shortfall} log_index={log_index}"),
        ))
        record_event(s, inv.id, "UNDERPAID", f"دریافتی {format_micro(received)} {inv.token}", now_int)
    return VerifyOutcome("underpaid", _underpaid_message(inv, received, net),
                         confirmations=confirmations, required_confirmations=int(net.confirmations))


async def _still_on_chain(rpc: RpcClient, inv: Invoice) -> bool:
    """قبل از PAID: رسید تراکنش هنوز موفق است و در همان بلاک قبلی است (در برابر reorg)."""
    rec = await rpc.get_receipt(inv.tx_hash)
    if rec is None or rec.get("status") != "0x1":
        return False
    return int(rec.get("blockNumber", "0x0"), 16) == inv.block_number


REORG_STRIKES_TO_REVERT = 3   # این‌قدر بررسی پیاپی بی‌نتیجه، قبل از برگشت فاکتور (در برابر RPC عقب‌افتاده)
MAX_TIP_REGRESSION = 50       # اگر سر زنجیره بیش از این بلاک به عقب برگردد، اسکن این شبکه متوقف می‌شود


async def _revert_detected(s, inv: Invoice, net: Network, now: int) -> str:
    """برگشت اتمیک یک DETECTED که تراکنشش از زنجیره رفته است.

    در همان تراکنش دیتابیس: وضعیت به PENDING (یا EXPIRED اگر مهلت گذشته)،
    هش و بلاک پاک می‌شوند، و ردیف مصرف‌شده‌ی این فاکتور حذف می‌شود تا تراکنش
    دوباره قابل استفاده باشد. اگر تراکنش دوباره در زنجیره بیاید، پرداخت دوباره دیده می‌شود.
    """
    from sqlalchemy import delete

    await s.execute(delete(ConsumedTransfer).where(
        ConsumedTransfer.chain_id == net.chain_id,
        ConsumedTransfer.tx_hash == inv.tx_hash,
        ConsumedTransfer.invoice_id == inv.id,
    ))
    old_tx = inv.tx_hash
    inv.status = "EXPIRED" if inv.expires_at < now else "PENDING"
    inv.tx_hash = None
    inv.block_number = None
    inv.underpaid_expires_at = None
    inv.reorg_strikes = 0
    record_event(s, inv.id, "REVERTED", old_tx, now)
    log.warning("invoice %s reverted: tx %s left the chain", inv.id, old_tx)
    return inv.status


async def _settle(tip: int, net: Network, rpc: RpcClient, now: int | None = None,
                   reverted: list[int] | None = None) -> list[int]:
    """DETECTED → PAID فقط وقتی تأییدها کافی است و تراکنش هنوز روی زنجیره است.

    - تراکنش در همان بلاک و موفق باشد: شمارنده‌ی خطا صفر می‌شود؛ اگر تأییدها کافی است، PAID.
    - تراکنش نباشد یا تغییر کرده باشد (reorg): شمارنده بالا می‌رود؛ بعد از چند بار پیاپی،
      فاکتور به‌صورت اتمیک برمی‌گردد (فقط وقتی RPC ناسازگار نیست).
    """
    paid: list[int] = []
    out_reverted = reverted
    now = now_ts() if now is None else now
    async with get_session() as s:
        # UNDERPAID هم همین چک reorg را دارد؛ فقط DETECTED خودکار PAID می‌شود، UNDERPAID منتظر مالک می‌ماند.
        rows = (await s.execute(
            select(Invoice).where(Invoice.network == net.key,
                                  Invoice.status.in_(["DETECTED", "UNDERPAID"]))
        )).scalars().all()
        for inv in rows:
            if inv.block_number is None:
                continue
            if await _still_on_chain(rpc, inv):
                inv.reorg_strikes = 0
                if inv.status == "DETECTED" and tip - inv.block_number + 1 >= net.confirmations:
                    inv.status = "PAID"
                    inv.paid_at = now
                    record_event(s, inv.id, "PAID", f"{tip - inv.block_number + 1} تأیید", now)
                    await redeem_coupon(s, inv, now)
                    paid.append(inv.id)
                continue
            inv.reorg_strikes = (inv.reorg_strikes or 0) + 1
            log.error("invoice %s: tx %s not on chain at block %s (strike %s/%s)",
                      inv.id, inv.tx_hash, inv.block_number, inv.reorg_strikes, REORG_STRIKES_TO_REVERT)
            if inv.reorg_strikes >= REORG_STRIKES_TO_REVERT:
                await _revert_detected(s, inv, net, now)
                if out_reverted is not None:
                    out_reverted.append(inv.id)
    return paid


async def _expire(now: int) -> int:
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice).where(Invoice.status == "PENDING", Invoice.expires_at < now)
        )).scalars().all()
        for inv in rows:
            inv.status = "EXPIRED"
            record_event(s, inv.id, "EXPIRED", "", now)
        return len(rows)


async def _check_tip(net: Network, tip: int) -> None:
    """سر زنجیره نباید ناگهان به عقب برگردد. اگر RPC عقب‌افتاده یا ناسازگار باشد، اسکن متوقف می‌شود.

    کمی عقب‌افتادن (تا MAX_TIP_REGRESSION بلاک) مجاز است، چون RPC پشتیبان ممکن است کمی دیرتر باشد.
    """
    async with get_session() as s:
        state = await s.get(ScanState, net.chain_id)
        if state is None:
            s.add(ScanState(chain_id=net.chain_id, last_block=tip))
            return
        if tip < state.last_block - MAX_TIP_REGRESSION:
            raise PaymentError(
                f"سر زنجیره از {state.last_block} به {tip} برگشت؛ اسکن متوقف شد تا RPC جلو بیاید"
            )
        state.last_block = max(state.last_block, tip)


async def settle_tick(net: Network, rpc: RpcClient, now: int | None = None) -> dict:
    """تأیید تأییدهای تراکنش‌های ثبت‌شده، برگشت reorg، و انقضای صورتحساب‌های قدیمی."""
    now_ts = _now() if now is None else now
    cid = await rpc.chain_id()
    if cid != net.chain_id:
        raise PaymentError(f"RPC با chainId={cid} پاسخ می‌دهد، ولی شبکه {net.chain_id} است")
    tip = await rpc.block_number()
    await _check_tip(net, tip)
    reverted: list[int] = []
    paid = await _settle(tip, net, rpc, now=now_ts, reverted=reverted)
    expired = await _expire(now_ts)
    return {"network": net.key, "tip": tip, "paid": paid, "expired": expired, "reverted": reverted}
