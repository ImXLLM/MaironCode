"""هندلر بات تلگرام با function-calling.

مرور: مدل با دیدن پیام کاربر، تشخیص می‌دهد کدام ابزار فروشگاه را
بخواند (جستجو، نمایش محصول، ثبت سفارش). ما نتیجه‌ی هر ابزار را به
مشاهده‌ی کاربر برمی‌گردانیم.
"""
from __future__ import annotations

import json
import logging

from aiogram import F, Router
from aiogram.types import Message
from openai import AsyncOpenAI
from snippet_01_config import (
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    OPENAI_MODEL,
    SYSTEM_PROMPT,
)
from snippet_02_database import get_session
from snippet_03_shop_tools import TOOLS_SCHEMA, run_tool

log = logging.getLogger("starter")
router = Router()

client = AsyncOpenAI(api_key=OPENAI_API_KEY or "missing-api-key", base_url=OPENAI_BASE_URL)

# تاریخچه کوتاه‌مدت برای روان‌سازی و حفظ context
_history: dict[int, list[dict]] = {}


MAX_HISTORY = 20  # سقف پیام‌ها برای هر کاربر؛ بدون آن حافظه بی‌حد رشد می‌کند


def _get_history(user_id: int) -> list[dict]:
    history = _history.setdefault(user_id, [{"role": "system", "content": SYSTEM_PROMPT}])
    if len(history) > MAX_HISTORY + 1:  # پرامپت سیستمی + آخرین پیام‌ها
        del history[1: len(history) - MAX_HISTORY]
    return history


@router.message(F.text, ~F.text.startswith("/"))
async def chat_handler(message: Message) -> None:
    if not OPENAI_API_KEY:
        await message.answer("⚠️ کلید API تنظیم نشده. فایل .env را بررسی کن.")
        return

    user_id = message.from_user.id
    history = _get_history(user_id)
    history.append({"role": "user", "content": message.text})

    await message.bot.send_chat_action(message.chat.id, action="typing")

    try:
        resp = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=history,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
        )
        choice = resp.choices[0].message
        tool_calls = choice.tool_calls

        if tool_calls:
            # مرحله‌ی ابزارها: ابزارها را اجرا می‌کنیم و نتیجه را به مدل برمی‌گردانیم
            await message.bot.send_chat_action(message.chat.id, action="typing")
            async with get_session() as session:
                for tc in tool_calls:
                    args = json.loads(tc.function.arguments)
                    if "user_id" not in args and tc.function.name == "place_order":
                        args["user_id"] = user_id
                    result = await run_tool(session, tc.function.name, args)
                    history.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result,
                        }
                    )
            # پاسخ نهایی مدل بعد از اجرای ابزارها
            final = await client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=history,
                tools=TOOLS_SCHEMA,
            )
            history.append({"role": "assistant", "content": final.choices[0].message.content})
            answer = final.choices[0].message.content
        else:
            history.append({"role": "assistant", "content": choice.content})
            answer = choice.content

    except Exception:
        log.exception("model call failed")
        history.pop()  # حذف پیام کاربر در صورت خطا
        await message.answer("⚠️ پاسخ از هوش مصنوعی گرفته نشد. دوباره تلاش کنید.")
        return

    for part in _split(answer):
        await message.answer(part)


def _split(text: str, limit: int = 4000) -> list[str]:
    """تقسیم پیام‌های طولانی بر اساس محدودیت تلگرام."""
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts
