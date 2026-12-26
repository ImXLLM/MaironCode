"""RPC: جایگزین، بک‌آف برای ۴۲۹/۵xx، و خطای دائمی بدون تکرار."""
import httpx
import pytest

from payments.networks import _fallbacks
from payments.rpc import RpcClient, RpcUnavailable

OK = {"jsonrpc": "2.0", "id": 1, "result": "0x38"}


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _recorder():
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    return waits, sleep


@pytest.mark.asyncio
async def test_retries_429_then_succeeds_with_backoff():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(429)
        return httpx.Response(200, json=OK)

    waits, sleep = _recorder()
    rpc = RpcClient("https://a", client=_client(handler), sleep=sleep, attempts_per_url=3)
    assert await rpc.chain_id() == 56
    assert calls["n"] == 3 and len(waits) == 2
    assert waits[1] > waits[0] * 0.9  # بک‌آف نمایی (با jitter)


@pytest.mark.asyncio
async def test_falls_back_to_next_url_when_first_keeps_failing():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if "primary" in str(request.url):
            return httpx.Response(503)
        return httpx.Response(200, json=OK)

    _, sleep = _recorder()
    rpc = RpcClient(["https://primary", "https://backup"], client=_client(handler), sleep=sleep,
                    attempts_per_url=2)
    assert await rpc.chain_id() == 56
    assert seen.count("https://primary") == 2 and seen[-1] == "https://backup"


@pytest.mark.asyncio
async def test_retry_after_header_is_respected():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "12"})
        return httpx.Response(200, json=OK)

    waits, sleep = _recorder()
    rpc = RpcClient("https://a", client=_client(handler), sleep=sleep, attempts_per_url=2)
    await rpc.chain_id()
    assert waits and waits[0] >= 6  # حداقل نصف ۱۲ ثانیه با jitter


@pytest.mark.asyncio
async def test_permanent_error_is_not_retried():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(400)

    waits, sleep = _recorder()
    rpc = RpcClient(["https://a", "https://b"], client=_client(handler), sleep=sleep)
    with pytest.raises(RuntimeError):
        await rpc.chain_id()
    assert calls["n"] == 1 and waits == []


@pytest.mark.asyncio
async def test_jsonrpc_rate_limit_code_is_retried_others_are_not():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                             "error": {"code": -32005, "message": "limit"}})
        return httpx.Response(200, json=OK)

    _, sleep = _recorder()
    rpc = RpcClient("https://a", client=_client(handler), sleep=sleep, attempts_per_url=2)
    assert await rpc.chain_id() == 56 and calls["n"] == 2

    def bad(request):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                         "error": {"code": -32602, "message": "invalid"}})

    rpc2 = RpcClient("https://a", client=_client(bad), sleep=sleep)
    with pytest.raises(RuntimeError):
        await rpc2.chain_id()


@pytest.mark.asyncio
async def test_network_errors_exhaust_all_urls_then_raise():
    def handler(request):
        raise httpx.ConnectError("down", request=request)

    waits, sleep = _recorder()
    rpc = RpcClient(["https://a", "https://b"], client=_client(handler), sleep=sleep, attempts_per_url=2)
    with pytest.raises(RpcUnavailable):
        await rpc.block_number()
    assert len(waits) == 2  # یک بک‌آف برای هر آدرس بین دو تلاش


def test_backoff_is_capped():
    assert RpcClient._backoff(30, None) <= 30.0
    assert RpcClient._backoff(0, 999) <= 30.0


def test_fallback_env_parsing_dedupes_and_trims():
    assert _fallbacks(" https://x , ,https://y,https://x ") == ("https://x", "https://y")
    assert _fallbacks("") == ()
