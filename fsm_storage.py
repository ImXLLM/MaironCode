"""ذخیره‌سازی ماندگار FSM از aiogram روی همان دیتابیس فروشگاه — فاز ۶ (بی‌Redis).

جایگزین MemoryStorage: state و data مکالمه در جدول fsm_states ذخیره می‌شوند تا
ری‌استارت بات وسط فلو (پرداخت با هش، تیکت پشتیبانی، فرم افزودن محصول مالک) مکالمه را پاک نکند.

قرارداد معنایی دقیقاً مثل MemoryStorage است:
- set_state فقط state را عوض می‌کند؛ set_data فقط data را (update_data در BaseStorage
  روی همین دو پیاده شده).
- clear() از aiogram = set_state(None) بعد set_data({})؛ ترکیب این دو ردیف را حذف می‌کند
  تا جدول با ردیف‌های خالی باد نکند.
- data باید JSON-پذیر باشد (همه‌ی هندلرهای فعلی همین‌طورند)؛ مقدار نامعتبر TypeError می‌دهد —
  بلند و واضح، نه خرابی خاموش.
"""
import json
import logging
from typing import Any, Mapping

from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey
from sqlalchemy import delete, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import sqlite as sqlite_dialect

from timeutil import now_ts

log = logging.getLogger("fsm_storage")

_KEY_COLUMNS = ["bot_id", "chat_id", "user_id", "thread_id",
                "business_connection_id", "destiny", "is_guest"]


def _key_values(key: StorageKey) -> dict[str, Any]:
    return {
        "bot_id": int(key.bot_id or 0),
        "chat_id": int(key.chat_id or 0),
        "user_id": int(key.user_id or 0),
        "thread_id": int(key.thread_id or 0),
        "business_connection_id": key.business_connection_id or "",
        "destiny": key.destiny or "default",
        "is_guest": bool(key.is_guest),
    }


class DatabaseStorage(BaseStorage):
    """FSM storage روی جدول fsm_states (همان session factory پروژه)."""

    async def _upsert(self, session, values: dict[str, Any], update_values: dict[str, Any]) -> None:
        from database import FsmState

        dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"
        ins = (postgresql.insert if dialect_name == "postgresql" else sqlite_dialect.insert)(FsmState)
        stmt = (ins.values(**values)
                .on_conflict_do_update(index_elements=_KEY_COLUMNS, set_=update_values))
        await session.execute(stmt)

    async def _fetch(self, session, values: dict[str, Any]):
        from database import FsmState

        stmt = select(FsmState).where(*[getattr(FsmState, c) == values[c] for c in _KEY_COLUMNS])
        return (await session.execute(stmt)).scalar_one_or_none()

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        from database import get_session

        state_str = getattr(state, "state", state)  # دفاعی: State یا str هر دو مجازند
        values = {**_key_values(key), "state": state_str, "data": "{}", "updated_at": now_ts()}
        async with get_session() as s:
            await self._upsert(s, values, {"state": state_str, "updated_at": values["updated_at"]})

    async def get_state(self, key: StorageKey) -> str | None:
        from database import get_session

        async with get_session() as s:
            row = await self._fetch(s, _key_values(key))
            return row.state if row is not None else None

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        from database import get_session

        payload = json.dumps(dict(data), ensure_ascii=False)
        values = {**_key_values(key), "state": None, "data": payload, "updated_at": now_ts()}
        async with get_session() as s:
            if not data:
                row = await self._fetch(s, _key_values(key))
                if row is None or row.state is None:
                    # clear() کامل شده: ردیف خالی می‌ماندنش فایده‌ای ندارد (دقیقاً مثل MemoryStorage)
                    if row is not None:
                        from database import FsmState

                        await s.execute(
                            delete(FsmState).where(
                                *[getattr(FsmState, c) == values[c] for c in _KEY_COLUMNS]))
                    return
            await self._upsert(s, values, {"data": payload, "updated_at": values["updated_at"]})

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        from database import get_session

        async with get_session() as s:
            row = await self._fetch(s, _key_values(key))
            if row is None or not row.data:
                return {}
            try:
                parsed = json.loads(row.data)
            except (TypeError, ValueError):
                log.warning("FSM data خراب برای کاربر %s؛ خالی برگردانده شد", key.user_id)
                return {}
            return parsed if isinstance(parsed, dict) else {}

    async def close(self) -> None:
        # sessionها به‌ازای هر عملیات ساخته می‌شوند؛ اتصال ماندگاری برای بستن نیست.
        return None
