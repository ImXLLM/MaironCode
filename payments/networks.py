"""تنظیمات شبکه‌ها و توکن‌های قابل قبول.

فعلاً فقط BSC با USDT فعال است. برای فعال‌کردن Base، فقط کافی است
DEPOSIT_ADDRESS_BASE و یک بلوک Network دیگر در load_networks اضافه شود
(USDC رسمی Base: 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913، ۶ رقم اعشار).
"""
from __future__ import annotations

import os
from dataclasses import dataclass

import config  # noqa: F401  (بارگذاری .env)


@dataclass(frozen=True)
class Token:
    symbol: str
    address: str
    decimals: int


@dataclass(frozen=True)
class Network:
    key: str
    chain_id: int
    rpc_url: str
    deposit_address: str
    confirmations: int
    tokens: tuple[Token, ...]
    rpc_fallbacks: tuple[str, ...] = ()

    @property
    def rpc_urls(self) -> tuple[str, ...]:
        """آدرس اصلی و پشتیبان‌ها، به ترتیب استفاده."""
        return (self.rpc_url, *self.rpc_fallbacks)


BSC_USDT = Token(symbol="USDT", address="0x55d398326f99059fF775485246999027B3197955", decimals=18)


def _fallbacks(raw: str) -> tuple[str, ...]:
    """فهرست آدرس‌های پشتیبان از متغیر با کاما؛ تکراری‌ها و خالی‌ها حذف می‌شوند."""
    seen: list[str] = []
    for part in raw.split(","):
        url = part.strip()
        if url and url not in seen:
            seen.append(url)
    return tuple(seen)


def load_networks() -> dict[str, Network]:
    """شبکه‌هایی را برمی‌گرداند که آدرس دریافت برایشان تنظیم شده است."""
    networks: dict[str, Network] = {}

    bsc_deposit = os.getenv("DEPOSIT_ADDRESS_BSC", "").strip()
    if bsc_deposit:
        networks["bsc"] = Network(
            key="bsc",
            chain_id=56,
            rpc_url=os.getenv("BSC_RPC_URL", "https://bsc-rpc.publicnode.com"),
            # پیش‌فرض‌ها با پروب زنده تأیید شده‌اند (chainId/block/receipt/block-ts/eth_call)؛
            # دو تای اول eth_getLogs هم دارند، dataseed برای logs محدود است (کد فعلی logs نمی‌خواهد).
            rpc_fallbacks=_fallbacks(os.getenv(
                "BSC_RPC_FALLBACK_URLS",
                "https://1rpc.io/bnb,https://rpc-bsc.48.club,https://bsc-dataseed.bnbchain.org")),
            deposit_address=bsc_deposit,
            confirmations=int(os.getenv("BSC_CONFIRMATIONS", "15")),
            tokens=(BSC_USDT,),
        )
    return networks
