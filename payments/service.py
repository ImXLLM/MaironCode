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
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import func, select

from database import get_session
from payments.models import ConsumedTransfer, Invoice
from payments.networks import Network
from payments.rpc import RpcClient, RpcUnavailable
from payments.usdt import (
    PaymentError,
    decode_transfer_log,
    format_micro,
    jitter_from_random,
    normalize_address,
    raw_to_micro,
)

log = logging.getLogger("payments.service")
INVOICE_TTL_SECS = 1800       # ۳۰ دقیقه
MAX_OPEN_INVOICES_PER_USER = 3  # سقف فاکتور PENDING برای هر کاربر؛ جلوی تمام شدن فضای مبلغ‌ها را می‌گیرد
CLOCK_SKEW_SECS = 60          # تحمل اختلاف ساعت بین بلاک و سرور
TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _now() -> int:
    return int(time.time())


async def create_invoice(
    user_id: int,
    base_micro: int,
    net: Network,
    token,
    product_id: int | None = None,
    ttl: int = INVOICE_TTL_SECS,
    now: int | None = None,
    rand: Callable[[], int] = lambda: secrets.randbits(32),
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

        for _ in range(50):
            expected = base_micro - jitter_from_random(rand())   # کمی کمتر از قیمت
            if expected > 0 and expected not in taken:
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
        )
        s.add(inv)
        await s.flush()
        return inv


@dataclass
class VerifyOutcome:
    """نتیجه‌ی بررسی هش: «detected» یعنی ثبت شد؛ «pending» یعنی هنوز در شبکه پیدا نشد."""
    state: str
    message: str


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
    if not TX_HASH_RE.match(tx):
        raise PaymentError("هش نامعتبر است. هش باید ۶۶ کاراکتر و با 0x شروع شود.")

    async with get_session() as s:
        inv = await s.get(Invoice, invoice_id)
    if inv is None:
        raise PaymentError("صورتحساب پیدا نشد.")
    if inv.user_id != user_id:
        raise PaymentError("این صورتحساب مال شما نیست.")
    if inv.status == "DETECTED" and inv.tx_hash == tx:
        return VerifyOutcome("detected", "این هش قبلاً ثبت شده و در انتظار تأیید شبکه است.")
    if inv.status not in ("PENDING", "EXPIRED"):
        raise PaymentError("این صورتحساب دیگر قابل پرداخت نیست.")

    net = nets.get(inv.network)
    if net is None:
        raise PaymentError("شبکه‌ی این صورتحساب فعال نیست.")
    token = next((t for t in net.tokens if t.symbol == inv.token), None)
    if token is None:
        raise PaymentError("توکن این صورتحساب فعال نیست.")
    deposit = normalize_address(net.deposit_address)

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
            if micro == inv.expected_micro:
                matches.append((int(log["logIndex"], 16), raw))
    except RpcUnavailable:
        return VerifyOutcome("pending", "شبکه‌ی پرداخت موقتاً در دسترس نیست. چند دقیقه بعد دوباره هش را بفرستید.")
    finally:
        await rpc.aclose()

    if not seen_amounts:
        raise PaymentError(f"این تراکنش پرداخت {inv.token} به آدرس فروشگاه ندارد.")
    if not matches:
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
        s.add(ConsumedTransfer(
            chain_id=net.chain_id, tx_hash=tx, log_index=log_index, token=token.symbol,
            to_address=deposit, amount_raw=str(raw), block_number=block, invoice_id=invoice_id,
        ))
    return VerifyOutcome("detected", "✅ تراکنش شما دریافت شد و در انتظار تأیید شبکه است. بعد از تأیید، فایل برایتان ارسال می‌شود.")


async def _still_on_chain(rpc: RpcClient, inv: Invoice) -> bool:
    """قبل از PAID: رسید تراکنش هنوز موفق است و در همان بلاک قبلی است (در برابر reorg)."""
    rec = await rpc.get_receipt(inv.tx_hash)
    if rec is None or rec.get("status") != "0x1":
        return False
    return int(rec.get("blockNumber", "0x0"), 16) == inv.block_number


async def _settle(tip: int, net: Network, rpc: RpcClient) -> list[int]:
    """DETECTED → PAID فقط وقتی تأییدها کافی است و تراکنش هنوز روی زنجیره است.
    اگر رسید تغییر کرده یا ناپدید شده، فاکتور PAID نمی‌شود و خطا ثبت می‌شود (fail-closed)."""
    paid: list[int] = []
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice).where(Invoice.network == net.key, Invoice.status == "DETECTED")
        )).scalars().all()
        for inv in rows:
            if inv.block_number is None or tip - inv.block_number + 1 < net.confirmations:
                continue
            if not await _still_on_chain(rpc, inv):
                log.error("invoice %s: tx %s no longer matches block %s (reorg?); not settled",
                          inv.id, inv.tx_hash, inv.block_number)
                continue
            inv.status = "PAID"
            paid.append(inv.id)
    return paid


async def _expire(now: int) -> int:
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice).where(Invoice.status == "PENDING", Invoice.expires_at < now)
        )).scalars().all()
        for inv in rows:
            inv.status = "EXPIRED"
        return len(rows)


async def settle_tick(net: Network, rpc: RpcClient, now: int | None = None) -> dict:
    """تأیید تأییدهای تراکنش‌های ثبت‌شده و انقضای صورتحساب‌های قدیمی."""
    cid = await rpc.chain_id()
    if cid != net.chain_id:
        raise PaymentError(f"RPC با chainId={cid} پاسخ می‌دهد، ولی شبکه {net.chain_id} است")
    tip = await rpc.block_number()
    paid = await _settle(tip, net, rpc)
    expired = await _expire(_now() if now is None else now)
    return {"network": net.key, "tip": tip, "paid": paid, "expired": expired}
