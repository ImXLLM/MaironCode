"""کلاینت JSON-RPC برای BSC با جایگزین و تلاش مجدد.

- چند آدرس RPC به ترتیب امتحان می‌شوند (اولی اصلی، بقیه پشتیبان).
- خطاهای گذرا (۴۲۹، ۵xx، قطعی شبکه، timeout و خطای محدودیت نرخ JSON-RPC)
  با بک‌آف نمایی و jitter دوباره امتحان می‌شوند؛ اگر Retry-After بود، رعایت می‌شود.
- خطاهای دائمی (مثل ۴۰۰ یا پاسخ نامعتبر) فوراً برمی‌گردند و تکرار نمی‌شوند.
- اگر همه‌ی آدرس‌ها شکست بخورند، RpcUnavailable برمی‌گردد؛ worker در آن تیک چیزی را تأیید نمی‌کند.
"""
from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# کدهای JSON-RPC که معمولاً یعنی «محدودیت نرخ» یا «نود موقتاً پاسخگو نیست»
RETRYABLE_RPC_CODES = frozenset({-32005, -32000})
MAX_BACKOFF = 30.0


class RpcUnavailable(RuntimeError):
    """همه‌ی آدرس‌های RPC بعد از تلاش مجدد پاسخ ندادند."""


class _Transient(Exception):
    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class RpcClient:
    def __init__(
        self,
        url: str | Sequence[str],
        client: httpx.AsyncClient | None = None,
        *,
        attempts_per_url: int = 3,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        urls = (url,) if isinstance(url, str) else tuple(url)
        if not urls:
            raise ValueError("حداقل یک آدرس RPC لازم است")
        self.urls = urls
        self.url = urls[0]  # سازگاری با کدهای قدیمی
        self.attempts_per_url = max(1, attempts_per_url)
        self._client = client or httpx.AsyncClient(timeout=10.0)
        self._sleep = sleep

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
            raise _Transient(f"HTTP {resp.status_code}", _retry_after(resp))
        if resp.status_code >= 400:
            raise RuntimeError(f"RPC {method} HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"RPC {method}: پاسخ JSON نامعتبر") from exc
        if "error" in body:
            err = body["error"] or {}
            if err.get("code") in RETRYABLE_RPC_CODES:
                raise _Transient(f"JSON-RPC {err.get('code')}: {err.get('message', '')}")
            raise RuntimeError(f"RPC {method} error: {err}")
        if "result" not in body:
            raise RuntimeError(f"RPC {method}: پاسخ بدون result")
        return body["result"]

    async def _call(self, method: str, params: list[Any]) -> Any:
        last: str = "بدون تلاش"
        for url in self.urls:
            for attempt in range(self.attempts_per_url):
                try:
                    return await self._post_once(url, method, params)
                except _Transient as exc:
                    last = f"{url}: {exc}"
                    if attempt + 1 < self.attempts_per_url:
                        await self._sleep(self._backoff(attempt, exc.retry_after))
                    continue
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
