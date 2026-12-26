"""کلاینت JSON-RPC نازک برای Base (فقط متدهای لازم)."""
from __future__ import annotations

from typing import Any, Optional

import httpx



class RpcClient:
    def __init__(self, url: str, client: Optional[httpx.AsyncClient] = None) -> None:
        self.url = url
        self._client = client or httpx.AsyncClient(timeout=10.0)

    async def _call(self, method: str, params: list[Any]) -> Any:
        resp = await self._client.post(
            self.url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        resp.raise_for_status()
        body = resp.json()
        if "error" in body:
            raise RuntimeError(f"RPC {method} error: {body['error']}")
        return body["result"]

    async def chain_id(self) -> int:
        return int(await self._call("eth_chainId", []), 16)

    async def block_number(self) -> int:
        return int(await self._call("eth_blockNumber", []), 16)

    async def get_receipt(self, tx_hash: str) -> Optional[dict[str, Any]]:
        """رسید تراکنش؛ اگر هنوز در بلاک نیست یا وجود ندارد، None."""
        return await self._call("eth_getTransactionReceipt", [tx_hash])

    async def get_block_timestamp(self, number: int) -> int:
        block = await self._call("eth_getBlockByNumber", [hex(number), False])
        return int(block["timestamp"], 16)

    async def aclose(self) -> None:
        await self._client.aclose()
