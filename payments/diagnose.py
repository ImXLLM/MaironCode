"""تشخیص فقط‌خواندنی یک تراکنش که خریدار گزارش مشکل داده است.

هیچ وضعیت فاکتوری را تغییر نمی‌دهد و هیچ تراکنشی نمی‌فرستد.
خروجی یک دلیل مشخص است تا خریدار و مالک بدانند مشکل کجاست.
"""
from __future__ import annotations

from dataclasses import dataclass

from database import get_session
from payments.models import Invoice
from payments.networks import Network
from payments.rpc import RpcClient
from payments.service import CLOCK_SKEW_SECS
from payments.usdt import (
    PaymentError,
    decode_transfer_log,
    format_micro,
    normalize_address,
    raw_to_micro,
)

REASON_TEXT = {
    "unsupported_token": "توکن این صورتحساب دیگر فعال نیست.",
    "not_found": "تراکنش در این شبکه پیدا نشد. اگر روی شبکه‌ی دیگری فرستاده‌اید، این‌جا پیدا نمی‌شود؛ "
                 "شبکه را بررسی کنید. اگر تازه فرستاده‌اید، چند دقیقه صبر کنید.",
    "failed_onchain": "تراکنش در شبکه ناموفق بوده و پولی منتقل نشده است.",
    "wrong_recipient": "در این تراکنش هیچ انتقال {token} به آدرس فروشگاه نیست.",
    "wrong_amount": "مبلغ ارسالی {seen} بود، ولی مبلغ دقیق این صورتحساب {expected} است.",
    "outside_window": "زمان این تراکنش با این صورتحساب نمی‌خواند (قبل از ساخت یا بعد از مهلت).",
    "amount_ok": "مبلغ و گیرنده درست است. هش را در بخش «📤 ارسال هش تراکنش» بفرستید تا بررسی شود.",
}


@dataclass(frozen=True)
class Diagnosis:
    reason: str
    detail: str


async def diagnose(rpc: RpcClient, net: Network, tx: str, inv: Invoice) -> Diagnosis:
    """دلیل مشکل تراکنش را پیدا می‌کند. اگر RPC در دسترس نباشد، RpcUnavailable بالا می‌آید."""
    token = next((t for t in net.tokens if t.symbol == inv.token), None)
    if token is None:
        return Diagnosis("unsupported_token", REASON_TEXT["unsupported_token"])

    receipt = await rpc.get_receipt(tx)
    if receipt is None:
        return Diagnosis("not_found", REASON_TEXT["not_found"])
    if receipt.get("status") != "0x1":
        return Diagnosis("failed_onchain", REASON_TEXT["failed_onchain"])

    deposit = normalize_address(net.deposit_address)
    seen: list[tuple[int | None, int]] = []
    for log in receipt.get("logs", []):
        if str(log.get("address", "")).lower() != token.address.lower():
            continue
        try:
            to_addr, raw = decode_transfer_log(log["topics"], log["data"])
        except (PaymentError, KeyError, ValueError):
            continue
        if to_addr != deposit:
            continue
        seen.append((raw_to_micro(raw, token.decimals), raw))

    if not seen:
        return Diagnosis("wrong_recipient", REASON_TEXT["wrong_recipient"].format(token=token.symbol))

    if not any(micro == inv.expected_micro for micro, _ in seen):
        shown = ", ".join(format_micro(m) if m is not None else f"مقدار خام {r}" for m, r in seen)
        return Diagnosis("wrong_amount", REASON_TEXT["wrong_amount"].format(
            seen=f"{shown} {token.symbol}", expected=f"{format_micro(inv.expected_micro)} {token.symbol}"))

    ts = await rpc.get_block_timestamp(int(receipt["blockNumber"], 16))
    if not (inv.created_at - CLOCK_SKEW_SECS <= ts <= inv.expires_at + CLOCK_SKEW_SECS):
        return Diagnosis("outside_window", REASON_TEXT["outside_window"])

    async with get_session() as s:
        status = (await s.get(Invoice, inv.id)).status
    return Diagnosis("amount_ok", f"{REASON_TEXT['amount_ok']} (وضعیت صورتحساب: {status})")
