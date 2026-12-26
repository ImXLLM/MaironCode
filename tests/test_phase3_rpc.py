"""فاز ۳ RPC: circuit breaker بین تیک‌ها، fallbackهای تأییدشده، قفل تک‌اینستنس."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

import database
from payments import worker
from payments.networks import load_networks
from payments.rpc import RpcCircuitBreaker, RpcClient, RpcUnavailable
from payments.usdt import JITTER_MAX, JITTER_MIN

OK = {"jsonrpc": "2.0", "id": 1, "result": "0x38"}


def _recorder():
    async def sleep(_seconds):
        return None
    return sleep


def _handler(counts: dict):
    def handler(request):
        url = str(request.url)
        counts[url] = counts.get(url, 0) + 1
        if "primary" in url:
            return httpx.Response(503)
        return httpx.Response(200, json=OK)
    return handler


# ---------- circuit breaker ----------

async def test_breaker_skips_open_primary_on_next_client():
    counts: dict = {}
    transport_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler(counts)))
    breaker = RpcCircuitBreaker(threshold=3, cooldown=60.0)
    urls = ["https://primary", "https://backup"]

    rpc1 = RpcClient(urls, client=transport_client, sleep=_recorder(), attempts_per_url=3, breaker=breaker)
    assert await rpc1.chain_id() == 56
    assert counts["https://primary"] == 3          # هر ۳ تلاش سوخت و مدار باز شد
    assert counts["https://backup"] == 1

    rpc2 = RpcClient(urls, client=transport_client, sleep=_recorder(), attempts_per_url=3, breaker=breaker)
    assert await rpc2.chain_id() == 56
    assert counts["https://primary"] == 3           # تیک بعدی مستقیم سراغ پشتیبان رفت
    assert counts["https://backup"] == 2
    await transport_client.aclose()


async def test_breaker_all_open_raises_without_any_call():
    counts: dict = {}
    breaker = RpcCircuitBreaker(threshold=2, cooldown=60.0)
    breaker.record_failure("https://primary")
    breaker.record_failure("https://primary")
    rpc = RpcClient("https://primary",
                    client=httpx.AsyncClient(transport=httpx.MockTransport(_handler(counts))),
                    sleep=_recorder(), breaker=breaker)
    with pytest.raises(RpcUnavailable):
        await rpc.chain_id()
    assert counts.get("https://primary", 0) == 0


def test_breaker_success_resets_and_cooldown_reopens():
    breaker = RpcCircuitBreaker(threshold=3, cooldown=60.0)
    breaker.record_failure("u"); breaker.record_failure("u")
    breaker.record_success("u")
    breaker.record_failure("u"); breaker.record_failure("u")
    assert breaker.available("u") is True            # فقط ۲ شکست پیاپی بعد از موفقیت
    breaker.record_failure("u")
    assert breaker.available("u") is False           # سومین شکست پیاپی: مدار باز


async def test_breaker_cooldown_expiry_allows_retry():
    breaker = RpcCircuitBreaker(threshold=1, cooldown=0.05)
    breaker.record_failure("u")
    assert breaker.available("u") is False
    await asyncio.sleep(0.06)
    assert breaker.available("u") is True


async def test_without_breaker_primary_is_retried_every_call():
    counts: dict = {}
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler(counts)))
    rpc = RpcClient(["https://primary", "https://backup"], client=client,
                    sleep=_recorder(), attempts_per_url=2)
    assert await rpc.chain_id() == 56
    assert await rpc.chain_id() == 56
    assert counts["https://primary"] == 4             # رفتار قدیمی بدون breaker
    await client.aclose()


# ---------- fallbackهای پیش‌فرض تأییدشده با پروب زنده ----------

def test_default_rpc_urls(monkeypatch):
    monkeypatch.delenv("BSC_RPC_URL", raising=False)
    monkeypatch.delenv("BSC_RPC_FALLBACK_URLS", raising=False)
    monkeypatch.setenv("DEPOSIT_ADDRESS_BSC", "0x" + "1" * 40)
    net = load_networks()["bsc"]
    assert net.rpc_urls == (
        "https://bsc-rpc.publicnode.com",
        "https://1rpc.io/bnb",
        "https://rpc-bsc.48.club",
        "https://bsc-dataseed.bnbchain.org",
    )


def test_jitter_space_capacity():
    assert JITTER_MAX - JITTER_MIN + 1 == 9_999


# ---------- قفل تک‌اینستنس ----------

async def test_instance_lock_sqlite_second_acquire_fails(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lock.db'}")
    monkeypatch.setattr(database, "engine", engine)
    first, second = worker._InstanceLock(), worker._InstanceLock()
    try:
        assert await first.acquire() is True
        assert await second.acquire() is False
    finally:
        await first.release()
    third = worker._InstanceLock()
    try:
        assert await third.acquire() is True
    finally:
        await third.release()
        await engine.dispose()


async def test_payment_loop_blocked_by_lock_never_ticks(monkeypatch):
    class _DenyLock:
        def __init__(self):
            pass

        async def acquire(self):
            return False

        async def release(self):
            return None

    monkeypatch.setattr(worker, "_InstanceLock", _DenyLock)
    monkeypatch.setattr(worker, "load_networks", lambda: {"bsc": object()})
    tick = AsyncMock()
    monkeypatch.setattr(worker, "payment_tick", tick)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "555001")
    bot = MagicMock()
    bot.send_message = AsyncMock()

    task = asyncio.create_task(worker.run_payment_loop(bot, interval=0.01))
    await asyncio.sleep(0.06)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    tick.assert_not_awaited()
    assert bot.send_message.await_count == 1           # فقط یک بار به مالک خبر داده شد
