"""کلاینت JSON-RPC برای BSC با جایگزین و تلاش مجدد.

- چند آدرس RPC به ترتیب امتحان می‌شوند (اولی اصلی، بقیه پشتیبان).
- خطاهای گذرا (۴۲۹، ۵xx، قطعی شبکه، timeout و خطای محدودیت نرخ JSON-RPC)
  با بک‌آف نمایی و jitter دوباره امتحان می‌شوند؛ اگر Retry-After بود، رعایت می‌شود.
- خطاهای دائمی (مثل ۴۰۰ یا پاسخ نامعتبر) فوراً برمی‌گردند و تکرار نمی‌شوند.
- اگر همه‌ی آدرس‌ها شکست بخورند، RpcUnavailable برمی‌گردد؛ worker در آن تیک چیزی را تأیید نمی‌کند.
- با RpcCircuitBreaker مشترک بین تیک‌ها: آدرسی که چند بار پیاپی خطای گذرا بدهد
  برای مدتی از چرخه خارج می‌شود تا هر تیک دوباره تایم‌اوت کاملش را نسوزاند.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

from timeutil import now_ts, to_local

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# کدهای JSON-RPC که معمولاً یعنی «محدودیت نرخ» یا «نود موقتاً پاسخگو نیست»
RETRYABLE_RPC_CODES = frozenset({-32005, -32000})
MAX_BACKOFF = 30.0


class RpcUnavailable(RuntimeError):
    """همه‌ی آدرس‌های RPC بعد از تلاش مجدد پاسخ ندادند."""


class _Transient(Exception):
    def __init__(self, reason: str, retry_after: float | None = None, rate_limited: bool = False) -> None:
        super().__init__(reason)
        self.retry_after = retry_after
        # 429 یا کد محدودیت‌ نرخ JSON-RPC: در متریک جدا از شکست عمومی شمرده می‌شود (فاز ۷)
        self.rate_limited = rate_limited


class RpcCircuitBreaker:
    """مدار‌شکن هر-آدرس بین فراخوانی‌ها (اشتراکی بین کلاینت‌های یک پروسه).

    فقط خطای گذرا شمرده می‌شود. بعد از `threshold` شکست پیاپی روی یک آدرس،
    آدرس برای `cooldown` ثانیه کنار گذاشته می‌شود و فراخوانی‌ها مستقیم سراغ
    پشتیبان می‌روند. موفقیت، شمارنده را صفر می‌کند. گذشتن cooldown یعنی یک
    فرصت دوباره با شمارنده‌ی صفر، نه فراموشی وضعیت.
    """

    def __init__(self, threshold: int = 3, cooldown: float = 60.0) -> None:
        self.threshold = max(1, threshold)
        self.cooldown = cooldown
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def available(self, url: str) -> bool:
        until = self._open_until.get(url)
        if until is None:
            return True
        if time.monotonic() < until:
            return False
        self._open_until.pop(url, None)
        self._failures[url] = 0
        return True

    def record_success(self, url: str) -> None:
        self._failures[url] = 0
        self._open_until.pop(url, None)

    def record_failure(self, url: str) -> None:
        failures = self._failures.get(url, 0) + 1
        self._failures[url] = failures
        if failures >= self.threshold:
            self._open_until[url] = time.monotonic() + self.cooldown


class RpcMetrics:
    """شمارنده‌ی تلاش‌های RPC به‌ازای آدرس و روز محلی (موفق / ناموفق / محدودیت‌ نرخ).

    فقط در حافظه‌ی پروسه است: گزارش تجمیعی روزانه (مانیتورینگ فاز ۷) آن را لاگ می‌کند؛
    ماندگارکردنش در DB برای این مقیاس لازم نیست و ری‌استارت فقط آمار «امروز تا اینجا» را از دست می‌دهد.
    """

    KINDS = ("ok", "fail", "rl")

    def __init__(self) -> None:
        self._data: dict[tuple[str, int], dict[str, int]] = {}

    def record(self, url: str, kind: str, day: int | None = None) -> None:
        if kind not in self.KINDS:
            raise ValueError(f"kind نامعتبر: {kind}")
        counters = self._data.setdefault(
            (url, to_local(now_ts()).toordinal() if day is None else day),
            {"ok": 0, "fail": 0, "rl": 0})
        counters[kind] += 1

    def snapshot(self, day: int | None = None) -> dict[str, dict[str, int]]:
        day = to_local(now_ts()).toordinal() if day is None else day
        return {url: dict(c) for (url, d), c in self._data.items() if d == day}

    def prune_before(self, day: int) -> None:
        for key in [k for k in self._data if k[1] < day]:
            del self._data[key]

    def reset(self) -> None:
        self._data.clear()


# نمونه‌ی اشتراکی پروسه (مثل مدارشکن): همه‌ی کلاینت‌های یک پروسه در همین شمارنده می‌نویسند.
METRICS = RpcMetrics()


class RpcClient:
    def __init__(
        self,
        url: str | Sequence[str],
        client: httpx.AsyncClient | None = None,
        *,
        attempts_per_url: int = 3,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        breaker: RpcCircuitBreaker | None = None,
        metrics: RpcMetrics | None = None,
    ) -> None:
        urls = (url,) if isinstance(url, str) else tuple(url)
        if not urls:
            raise ValueError("حداقل یک آدرس RPC لازم است")
        self.urls = urls
        self.url = urls[0]  # سازگاری با کدهای قدیمی
        self.attempts_per_url = max(1, attempts_per_url)
        # اتصال سریع fail می‌شود، خواندن جواب حداکثر ۵ ثانیه؛ قبلاً ۱۰ ثانیه‌ی یکدست بود
        # یعنی بدترین حالت آویزان‌بودن یک آدرس برای هر فراخوانی ~۳۰ ثانیه می‌سوخت.
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=5.0))
        self._sleep = sleep
        self._breaker = breaker
        self._metrics = metrics or METRICS

    @staticmethod
    def _backoff(attempt: int, retry_after: float | None) -> float:
        base = min(MAX_BACKOFF, 2.0 ** attempt)
        if retry_after is not None:
            base = max(base, min(MAX_BACKOFF, retry_after))
        return base * random.uniform(0.5, 1.0)  # jitter تا همه‌ی تلاش‌ها همزمان نشوند

    async def _post_once(self, url: str, method: str, params: list[Any]) -> Any:
        try:
            resp = await self._client.post(
                url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise _Transient(f"شبکه: {exc.__class__.__name__}") from exc

        if resp.status_code in RETRYABLE_STATUS:
            raise _Transient(f"HTTP {resp.status_code}", _retry_after(resp),
                             rate_limited=resp.status_code == 429)
        if resp.status_code >= 400:
            raise RuntimeError(f"RPC {method} HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"RPC {method}: پاسخ JSON نامعتبر") from exc
        if "error" in body:
            err = body["error"] or {}
            if err.get("code") in RETRYABLE_RPC_CODES:
                raise _Transient(f"JSON-RPC {err.get('code')}: {err.get('message', '')}", rate_limited=True)
            raise RuntimeError(f"RPC {method} error: {err}")
        if "result" not in body:
            raise RuntimeError(f"RPC {method}: پاسخ بدون result")
        return body["result"]

    async def _call(self, method: str, params: list[Any]) -> Any:
        last: str = "بدون تلاش"
        for url in self.urls:
            if self._breaker is not None and not self._breaker.available(url):
                last = f"{url}: circuit open"
                continue
            for attempt in range(self.attempts_per_url):
                try:
                    result = await self._post_once(url, method, params)
                except _Transient as exc:
                    self._metrics.record(url, "rl" if exc.rate_limited else "fail")
                    last = f"{url}: {exc}"
                    if self._breaker is not None:
                        self._breaker.record_failure(url)
                    if attempt + 1 < self.attempts_per_url:
                        await self._sleep(self._backoff(attempt, exc.retry_after))
                    continue
                except RuntimeError:
                    self._metrics.record(url, "fail")   # خطای دائمی: یک تلاش، یک شمارش، سپس پرتاب
                    raise
                self._metrics.record(url, "ok")
                if self._breaker is not None:
                    self._breaker.record_success(url)
                return result
            # این آدرس تمام شد؛ به آدرس بعدی می‌رویم
        raise RpcUnavailable(f"RPC {method} در همه‌ی آدرس‌ها ناموفق بود ({last})")

    async def chain_id(self) -> int:
        return int(await self._call("eth_chainId", []), 16)

    async def block_number(self) -> int:
        return int(await self._call("eth_blockNumber", []), 16)

    async def get_receipt(self, tx_hash: str) -> dict[str, Any] | None:
        """رسید تراکنش؛ اگر هنوز در بلاک نیست یا وجود ندارد، None."""
        return await self._call("eth_getTransactionReceipt", [tx_hash])

    async def get_block_timestamp(self, number: int) -> int:
        block = await self._call("eth_getBlockByNumber", [hex(number), False])
        return int(block["timestamp"], 16)

    async def eth_call(self, to: str, data: str) -> str:
        """فراخوانی فقط‌خواندنی یک قرارداد (eth_call). هیچ تراکنشی ساخته یا فرستاده نمی‌شود."""
        return await self._call("eth_call", [{"to": to, "data": data}, "latest"])

    async def aclose(self) -> None:
        await self._client.aclose()


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None
