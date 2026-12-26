"""موجودی خزانه برای مالک: فقط خواندن (read-only).

این ماژول هیچ امضا، ساخت یا ارسال تراکنش ندارد. فقط `balanceOf` را روی قرارداد توکن
با eth_call می‌خواند، برای آدرس دریافت فروشگاه.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from payments.networks import Network
from payments.rpc import RpcClient, RpcUnavailable
from payments.usdt import normalize_address

BALANCE_OF_SELECTOR = "0x70a08231"  # keccak("balanceOf(address)")[:4]


@dataclass(frozen=True)
class Balance:
    network: str
    token: str
    micro: int | None      # None اگر خوانده نشد
    error: str | None = None


def balance_of_calldata(holder: str) -> str:
    """داده‌ی eth_call برای balanceOf(holder): selector + آدرس با padding به ۳۲ بایت."""
    addr = normalize_address(holder)[2:]
    return BALANCE_OF_SELECTOR + addr.rjust(64, "0")


def raw_to_floor_micro(raw: int, decimals: int) -> int:
    """تبدیل به میکرو-USDT با گرد کردن به پایین؛ برای نمایش موجودی، باقی‌مانده را نادیده می‌گیریم."""
    if decimals <= 6:
        return raw * 10 ** (6 - decimals)
    return raw // 10 ** (decimals - 6)


async def read_balances(
    nets: Mapping[str, Network],
    rpc_factory: Callable[[tuple[str, ...]], RpcClient] = RpcClient,
) -> list[Balance]:
    out: list[Balance] = []
    for key, net in nets.items():
        rpc = rpc_factory(net.rpc_urls)
        try:
            for token in net.tokens:
                try:
                    hex_result = await rpc.eth_call(token.address, balance_of_calldata(net.deposit_address))
                    raw = int(hex_result, 16) if hex_result and hex_result != "0x" else 0
                    out.append(Balance(key, token.symbol, raw_to_floor_micro(raw, token.decimals)))
                except RpcUnavailable:
                    out.append(Balance(key, token.symbol, None, "RPC در دسترس نیست"))
                except (RuntimeError, ValueError) as exc:
                    out.append(Balance(key, token.symbol, None, f"خطا: {exc.__class__.__name__}"))
        finally:
            await rpc.aclose()
    return out
