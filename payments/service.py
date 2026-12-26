"""سرویس پرداخت USDT چندشبکه‌ای: ساخت صورتحساب، اسکن، تأیید، انقضا.

  create_invoice → PENDING (مبلغ = قیمت + جیتر یکتا برای (شبکه، توکن، آدرس))
  scan_once      → لاگ Transfer هر توکن را می‌خواند؛ مبلغ دقیق یک PENDING → DETECTED؛
                   وقتی تأییدها به حد شبکه رسید → PAID؛ مهلت تمام شد → EXPIRED.
"""
from __future__ import annotations

import secrets
import time
from typing import Callable, Optional

from sqlalchemy import select

from database import get_session
from payments.models import ConsumedTransfer, Invoice, ScanState
from payments.networks import Network, Token
from payments.rpc import RpcClient
from payments.usdt import (
    PaymentError,
    decode_transfer_log,
    jitter_from_random,
    normalize_address,
    raw_to_micro,
)

INVOICE_TTL_SECS = 1800       # ۳۰ دقیقه، مثل 0x
LOG_CHUNK_BLOCKS = 100        # محدودیت eth_getLogs


def _now() -> int:
    return int(time.time())


async def create_invoice(
    user_id: int,
    base_micro: int,
    net: Network,
    token: Token,
    product_id: Optional[int] = None,
    ttl: int = INVOICE_TTL_SECS,
    now: Optional[int] = None,
    rand: Callable[[], int] = lambda: secrets.randbits(32),
) -> Invoice:
    if base_micro <= 0:
        raise PaymentError("قیمت باید مثبت باشد")
    deposit = normalize_address(net.deposit_address)
    now = _now() if now is None else now

    async with get_session() as s:
        taken = set((await s.execute(
            select(Invoice.expected_micro).where(
                Invoice.network == net.key,
                Invoice.token == token.symbol,
                Invoice.deposit_address == deposit,
                Invoice.status == "PENDING",
            )
        )).scalars().all())

        for _ in range(50):
            expected = base_micro + jitter_from_random(rand())
            if expected not in taken:
                break
        else:
            raise PaymentError("جای خالی برای مبلغ یکتا پیدا نشد، دوباره تلاش کنید")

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


async def _apply_logs(logs: list[dict], net: Network, token: Token, deposit: str) -> int:
    fresh = 0
    async with get_session() as s:
        for log in logs:
            tx = log["transactionHash"].lower()
            idx = int(log["logIndex"], 16)
            block = int(log["blockNumber"], 16)
            to_addr, raw = decode_transfer_log(log["topics"], log["data"])
            if to_addr != deposit:
                continue
            if await s.get(ConsumedTransfer, (net.chain_id, tx, idx)) is not None:
                continue  # ضد تکرار

            micro = raw_to_micro(raw, token.decimals)
            inv = None
            if micro is not None:
                inv = (await s.execute(
                    select(Invoice).where(
                        Invoice.network == net.key,
                        Invoice.token == token.symbol,
                        Invoice.deposit_address == deposit,
                        Invoice.status == "PENDING",
                        Invoice.expected_micro == micro,
                    )
                )).scalars().first()

            if inv is not None:
                inv.status = "DETECTED"
                inv.tx_hash = tx
                inv.block_number = block

            s.add(ConsumedTransfer(
                chain_id=net.chain_id, tx_hash=tx, log_index=idx, token=token.symbol,
                to_address=to_addr, amount_raw=str(raw), block_number=block,
                invoice_id=inv.id if inv is not None else None,
            ))
            fresh += 1
    return fresh


async def _settle(tip: int, net: Network) -> list[int]:
    paid: list[int] = []
    async with get_session() as s:
        rows = (await s.execute(
            select(Invoice).where(Invoice.network == net.key, Invoice.status == "DETECTED")
        )).scalars().all()
        for inv in rows:
            if inv.block_number is not None and tip - inv.block_number + 1 >= net.confirmations:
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


async def scan_once(
    net: Network,
    rpc: RpcClient,
    now: Optional[int] = None,
) -> dict:
    """یک دور اسکن برای یک شبکه. قبل از هر کار، chainId را با تنظیمات مقایسه می‌کند."""
    cid = await rpc.chain_id()
    if cid != net.chain_id:
        raise PaymentError(f"RPC با chainId={cid} پاسخ می‌دهد، ولی شبکه‌ی تنظیم‌شده {net.chain_id} است")

    deposit = normalize_address(net.deposit_address)
    tip = await rpc.block_number()

    async with get_session() as s:
        state = await s.get(ScanState, net.chain_id)
        start = state.last_block + 1 if state else max(tip - net.confirmations, 0)

    # یک بلاک عقب‌تر از tip اسکن می‌کنیم: نودهای RPC ممکن است head متفاوتی داشته باشند
    # و بازه تا tip را رد کنند. تأیید پرداخت هم با این تغییر فقط یک بلاک دیرتر می‌شود.
    scan_to = max(tip - 1, 0)
    new_logs = 0
    if start <= scan_to:
        for lo in range(start, scan_to + 1, LOG_CHUNK_BLOCKS):
            hi = min(lo + LOG_CHUNK_BLOCKS - 1, scan_to)
            for token in net.tokens:
                logs = await rpc.get_transfer_logs(lo, hi, token.address, deposit)
                new_logs += await _apply_logs(logs, net, token, deposit)
            async with get_session() as s:
                st = await s.get(ScanState, net.chain_id)
                if st is None:
                    s.add(ScanState(chain_id=net.chain_id, last_block=hi))
                else:
                    st.last_block = hi

    paid_ids = await _settle(tip, net)
    expired = await _expire(_now() if now is None else now)
    return {"network": net.key, "tip": tip, "new_logs": new_logs, "paid": paid_ids, "expired": expired}
