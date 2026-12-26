"""منطق خالص پرداخت USDT روی BSC (بدون IO).

پورت‌شده از ImXLLM/0x (store_money + قوانین worker) با همان ایده‌ها:
- مبلغ‌ها به‌صورت عدد صحیح میکرو-USDT (۱۰⁻⁶) نگه داشته می‌شوند؛ هیچ float وجود ندارد.
- هر صورتحساب مبلغی کمی کمتر از قیمت می‌گیرد (جیتر کمتر از ۰٫۰۱ دلار) تا مبلغ‌ها یکتا بمانند.
  تأیید پرداخت با هش تراکنش انجام می‌شود، نه با حدس زدن از روی مبلغ.
- لاگ Transfer با topic0 استاندارد ERC-20 دیکد می‌شود.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MICRO = 1_000_000                 # 1 USDT = 10^6 میکرو
JITTER_MIN = 1                    # 0.000001 USDT (کم‌ترین کسری)
JITTER_MAX = 9_999                # 0.009999 USDT (کمتر از یک سنت)
# ظرفیت فیزیکی: بازه جیتر ۹٬۹۹۹ مقدار دارد؛ یعنی در یک لحظه حداکثر همین تعداد
# فاکتور PENDING با یک قیمت یکتا (روی یک آدرس دریافت) می‌تواند باز باشد.
# در بار ۱M بازدید/ماه اوج هم‌زمانی کل فروشگاه ~۵۳۰ فاکتور است؛ سقف هر قیمت بسیار دورتر است.
TRANSFER_TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")  # fullmatch لازم است؛ $ با خط جدید انتهایی هم تطبیق می‌دهد


class PaymentError(ValueError):
    """خطای قابل نمایش/قابل لاگ در لایه‌ی پرداخت."""


def usdt_to_micro(amount: str) -> int:
    """رشته‌ی مبلغ (مثلاً '35' یا '12.5') را به میکرو تبدیل می‌کند. حداکثر ۶ رقم اعشار."""
    try:
        d = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        raise PaymentError(f"مبلغ نامعتبر: {amount!r}")
    if not d.is_finite():
        raise PaymentError("مبلغ باید عدد معتبر باشد")
    if d <= 0:
        raise PaymentError("مبلغ باید مثبت باشد")
    try:
        micro = d * MICRO
    except ArithmeticError:  # نماهای بسیار بزرگ مثل 1E1000000 خطای Overflow می‌دهند
        raise PaymentError(f"مبلغ نامعتبر: {amount!r}")
    if micro != micro.to_integral_value():
        raise PaymentError("مبلغ نباید بیش از ۶ رقم اعشار داشته باشد")
    return int(micro)


def format_micro(micro: int) -> str:
    sign = "-" if micro < 0 else ""
    m = abs(micro)
    return f"{sign}{m // MICRO}.{m % MICRO:06d}"


def jitter_from_random(r: int) -> int:
    """یک عدد تصادفی ۳۲ بیتی را به جیتر در بازه‌ی [JITTER_MIN, JITTER_MAX] تبدیل می‌کند.

    جیتر از قیمت کم می‌شود (صورتحساب = قیمت − جیتر).
    """
    span = JITTER_MAX - JITTER_MIN + 1
    return JITTER_MIN + (r % span)


def is_valid_address(addr: str | None) -> bool:
    return bool(addr and _ADDR_RE.fullmatch(addr))


def normalize_address(addr: str) -> str:
    if not is_valid_address(addr):
        raise PaymentError(f"آدرس نامعتبر: {addr!r}")
    return addr.lower()


def decode_transfer_log(topics: list[str], data: str) -> tuple[str, int]:
    """لاگ Transfer(address indexed from, address indexed to, uint256 value) را دیکد می‌کند.

    خروجی: (آدرس مقصد با حروف کوچک، مقدار خام با واحد کوچک‌ترین توکن).
    """
    if len(topics) != 3 or topics[0].lower() != TRANSFER_TOPIC0:
        raise PaymentError("لاگ Transfer استاندارد ERC-20 نیست")
    if len(topics[2]) != 66:
        raise PaymentError("topic مقصد شکل معتبر ندارد")
    to_addr = "0x" + topics[2][-40:].lower()
    if not (isinstance(data, str) and data.startswith("0x") and len(data) == 66):
        raise PaymentError("داده‌ی مقدار شکل معتبر ندارد")
    return to_addr, int(data, 16)


def raw_to_micro(raw: int, decimals: int) -> int | None:
    """مقدار خام توکن (واحد کوچک‌ترین) را به میکرو-USDT تبدیل می‌کند.

    اگر مقدار جای اعشار بیشتری از ۶ داشته باشد و باقیمانده دارد، None برمی‌گرداند
    (چنین پرداختی با هیچ صورتحسابی تطبیق نمی‌شود).
    """
    if decimals <= 6:
        return raw * 10 ** (6 - decimals)
    factor = 10 ** (decimals - 6)
    if raw % factor:
        return None
    return raw // factor


def is_settled(expected_micro: int, paid_micro: int, confirmations: int, depth: int) -> bool:
    """تسویه فقط وقتی: مبلغ دقیقاً برابر باشد و تعداد تأییدها به حد برسد."""
    return paid_micro == expected_micro and confirmations >= depth
