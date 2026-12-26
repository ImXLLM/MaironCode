"""کلاینت JSON-RPC نازک برای Base (فقط متدهای لازم)."""
from __future__ import annotations

from typing import Any, Optional

import httpx

from payments.usdt import TRANSFER_TOPIC0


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

    async def get_transfer_logs(
        self, from_block: int, to_block: int, token: str, to_address: str
    ) -> list[dict[str, Any]]:
        """لاگ‌های Transfer توکن به یک آدرس مقصد در بازه‌ی بلاکی."""
        padded_to = "0x" + "0" * 24 + to_address.lower()[2:]
        return await self._call(
            "eth_getLogs",
            [{
                "fromBlock": hex(from_block),
                "toBlock": hex(to_block),
                "address": token,
                "topics": [TRANSFER_TOPIC0, None, padded_to],
            }],
        )

    async def aclose(self) -> None:
        await self._client.aclose()
