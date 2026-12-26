from zoneinfo import ZoneInfo

"""آزمون‌های property و fuzz برای محاسبات پول، تجزیه‌ی ورودی‌های شبکه، و مرزهای متن.

به‌جای چند مثال دستی، هر ویژگی برای صدها ورودی تصادفی (و مرزی) بررسی می‌شود.
"""
import re
from datetime import datetime
from fractions import Fraction
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from handlers import chat
from payments import service
from payments.health import STALE_SECS, classify
from payments.models import WorkerHeartbeat
from payments.timeline import render_timeline
from payments.treasury import raw_to_floor_micro
from payments.usdt import (
    JITTER_MAX,
    JITTER_MIN,
    MICRO,
    PaymentError,
    decode_transfer_log,
    format_micro,
    is_valid_address,
    jitter_from_random,
    raw_to_micro,
    usdt_to_micro,
)
from timeutil import fmt_remaining, local_midnight_ts, to_local

FAST = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


# ---------- پول: جیتر، مبلغ دقیق، تبدیل واحد ----------

@FAST
@given(st.integers(min_value=0, max_value=2**32 - 1))
def test_jitter_always_in_window(r):
    j = jitter_from_random(r)
    assert JITTER_MIN <= j <= JITTER_MAX


@FAST
@given(st.integers(min_value=0, max_value=10**12), st.integers(min_value=0, max_value=2**32 - 1))
def test_invoice_amount_is_price_minus_small_jitter(base, r):
    expected = base - jitter_from_random(r)
    if base < JITTER_MAX + 1:
        return
    assert 0 < expected < base
    assert JITTER_MIN <= base - expected <= JITTER_MAX


@FAST
@given(st.integers(min_value=1, max_value=10**15))
def test_format_then_parse_is_identity(micro):
    assert usdt_to_micro(format_micro(micro)) == micro


@FAST
@given(st.integers(min_value=-10**15, max_value=10**15))
def test_format_micro_always_six_decimals(micro):
    text = format_micro(micro)
    whole, frac = text.lstrip("-").split(".")
    assert len(frac) == 6 and frac.isdigit() and whole.isdigit()
    assert (Fraction(text) * MICRO) == micro


@FAST
@given(st.text(alphabet="0123456789.-+eE x", max_size=20))
def test_usdt_parser_accepts_only_exact_positive_amounts(text):
    try:
        micro = usdt_to_micro(text)
    except PaymentError:
        return
    assert isinstance(micro, int) and micro > 0
    assert Fraction(text.strip()) * MICRO == micro


@FAST
@given(st.integers(min_value=0, max_value=10**30), st.integers(min_value=0, max_value=36))
def test_raw_to_micro_is_exact_or_none(raw, decimals):
    out = raw_to_micro(raw, decimals)
    exact = Fraction(raw) * MICRO / Fraction(10) ** decimals
    if out is None:
        assert exact.denominator != 1
    else:
        assert Fraction(out) == exact


@FAST
@given(st.integers(min_value=0, max_value=10**30), st.integers(min_value=0, max_value=36))
def test_treasury_floor_never_overstates_balance(raw, decimals):
    floor = raw_to_floor_micro(raw, decimals)
    assert floor * 10 ** max(decimals - 6, 0) <= raw * 10 ** max(6 - decimals, 0) or decimals < 6
    assert Fraction(floor) <= Fraction(raw) * MICRO / Fraction(10) ** decimals < floor + 1


# ---------- ورودی‌های شبکه و هش ----------

@FAST
@given(st.text(max_size=80))
def test_tx_hash_regex_rejects_everything_but_66_char_hex(text):
    ok = service.TX_HASH_RE.fullmatch(text) is not None
    expected = len(text) == 66 and text.startswith("0x") and all(
        c in "0123456789abcdefABCDEF" for c in text[2:])
    assert ok == expected


@FAST
@given(st.from_regex(r"0x[0-9a-f]{64}", fullmatch=True))
def test_tx_hash_rejects_trailing_newline(h):
    assert service.TX_HASH_RE.fullmatch(h + "\n") is None
    assert service.TX_HASH_RE.fullmatch(h) is not None


@FAST
@given(st.text(max_size=60))
def test_address_validator_rejects_newline_suffix(text):
    addr = "0x" + "a" * 40
    assert is_valid_address(addr)
    assert not is_valid_address(addr + "\n")
    assert is_valid_address(text) == (
        len(text) == 42 and text.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in text[2:]))


@FAST
@given(st.lists(st.text(max_size=70), max_size=4), st.text(max_size=90))
def test_transfer_decoder_never_crashes(topics, data):
    try:
        to_addr, value = decode_transfer_log(topics, data)
    except PaymentError:
        return
    assert len(to_addr) == 42 and to_addr == to_addr.lower()
    assert value >= 0


@FAST
@given(st.integers(min_value=0, max_value=2**256 - 1), st.integers(min_value=0, max_value=2**160 - 1))
def test_transfer_decoder_round_trip(value, to_int):
    to = "0x" + format(to_int, "040x")
    topics = [TOPIC0, "0x" + "0" * 24 + "11" * 20, "0x" + "0" * 24 + format(to_int, "040x")]
    data = "0x" + format(value, "064x")
    assert decode_transfer_log(topics, data) == (to, value)


# ---------- متن: تقسیم پیام، پاک‌سازی مارک‌داون، کاتالوگ ----------

@FAST
@given(st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=9000),
       st.integers(min_value=50, max_value=4096))
def test_split_keeps_every_part_under_limit_and_loses_nothing(text, limit):
    parts = chat._split(text, limit=limit)
    assert all(len(p) <= limit for p in parts)
    assert "".join(parts).replace("\n", "") == text.replace("\n", "")


@FAST
@given(st.text(max_size=400))
def test_plain_text_has_no_markdown_marks(text):
    out = chat._plain(text)
    assert "*" not in out and "`" not in out and "__" not in out
    assert not any(re.match(r"[ \t]*#", line) for line in out.split("\n"))


@FAST
@given(st.text(max_size=400), st.text(max_size=60), st.integers(min_value=0, max_value=10**9))
def test_catalog_line_is_single_line_and_bounded(desc, name, price):
    row = SimpleNamespace(name=name, description=desc, price_usdt_micro=price or None,
                          sale_price_usdt_micro=None, version=None, tags=None)
    text = chat._format_catalog([row])
    assert len(text.split("\n")) == 1
    assert len(text) <= len(name) + 200 + 200  # توضیحات کوتاه می‌شود


@FAST
@given(st.lists(st.integers(min_value=0, max_value=20000), min_size=1, max_size=200))
def test_ai_daily_quota_is_never_exceeded(gaps):
    from collections import Counter

    from timeutil import SHOP_TZ

    chat._last_call.clear()
    chat._day_calls.clear()
    original = chat.MAX_CALLS_PER_DAY
    chat.MAX_CALLS_PER_DAY = 7
    per_day: Counter = Counter()
    now = 1_800_000_000
    last_allowed = None
    try:
        for g in gaps:
            now += g
            if chat._allow_call(42, float(now)) is None:
                per_day[datetime.fromtimestamp(now, tz=SHOP_TZ).date()] += 1
                if last_allowed is not None:
                    assert now - last_allowed >= chat.MIN_SECONDS_BETWEEN
                last_allowed = now
        assert all(v <= 7 for v in per_day.values())
    finally:
        chat.MAX_CALLS_PER_DAY = original


@FAST
@given(st.integers(min_value=1, max_value=10**6))
def test_conversation_store_stays_bounded(n):
    store: dict[int, int] = {}
    for i in range(min(n, chat.MAX_TRACKED_USERS + 50)):
        store[i] = i
        chat._bound(store)
    assert len(store) <= chat.MAX_TRACKED_USERS


# ---------- زمان ----------

def _minutes_in(text: str) -> int:
    """متن «۱ ساعت و ۵ دقیقه» را به دقیقه تبدیل می‌کند تا مقایسه‌ی ترتیب ممکن شود."""
    import re
    nums = [int(n) for n in re.findall(r"\d+", text)]
    if "ساعت" in text and "دقیقه" in text:
        return nums[0] * 60 + nums[1]
    if "ساعت" in text:
        return nums[0] * 60
    return nums[0]


@FAST
@given(st.integers(min_value=1, max_value=10**6))
def test_remaining_time_text_is_monotonic(seconds):
    assert _minutes_in(fmt_remaining(seconds)) <= _minutes_in(fmt_remaining(seconds + 60))
    assert fmt_remaining(0) == "منقضی شده"


@FAST
@given(st.integers(min_value=1_000_000_000, max_value=4_000_000_000))
def test_local_midnight_is_at_most_one_local_day_ago(now):
    tz = ZoneInfo("Africa/Cairo")
    import timeutil
    original = timeutil.SHOP_TZ
    timeutil.SHOP_TZ = tz
    try:
        mid = local_midnight_ts(now)
        assert mid <= now < mid + 25 * 3600
        # اولین لحظه‌ی همان روز محلی است. در روز تغییر ساعت، ممکن است 00:00 وجود نداشته باشد
        # (مثلاً قاهره در آوریل از 00:00 به 01:00 می‌رود) و روز از 01:00 شروع می‌شود.
        assert to_local(mid).date() == to_local(now).date()
        assert to_local(mid - 1).date() < to_local(mid).date()
    finally:
        timeutil.SHOP_TZ = original


@FAST
@given(st.integers(min_value=0, max_value=5_000_000), st.integers(min_value=0, max_value=5_000_000))
def test_heartbeat_state_depends_only_on_age(beat, now):
    row = WorkerHeartbeat(name="payments", last_beat=beat)
    state = classify(row, now)
    age = now - beat
    if age > STALE_SECS:
        assert state == "STALE"
    else:
        assert state == "OK"
    assert classify(None, now) == "NEVER"


@FAST
@given(st.lists(st.tuples(st.sampled_from(["CREATED", "PAID", "DELIVERED", "EXPIRED"]),
                          st.integers(min_value=0, max_value=2_000_000_000),
                          st.text(max_size=300)), max_size=20))
def test_timeline_render_never_crashes(events):
    rows = [SimpleNamespace(kind=k, at=a, detail=d) for k, a, d in events]
    text = render_timeline(rows)
    assert isinstance(text, str) and text
    assert len(text.split("\n")) == max(len(rows), 1)


# ---------- regression: باگ‌هایی که fuzz پیدا کرد ----------

def test_regression_single_long_line_is_split_for_telegram():
    """قبلاً یک خط بی‌شکست بیش از ۴۰۰۰ کاراکتر به‌صورت یک پیام بزرگ‌تر از حد تلگرام می‌رفت."""
    parts = chat._split("x" * 9000 + "\n" + "y" * 10, limit=4000)
    assert all(len(p) <= 4000 for p in parts)
    assert "".join(parts).replace("\n", "") == "x" * 9000 + "y" * 10


def test_regression_huge_exponent_is_a_payment_error_not_overflow():
    with pytest.raises(PaymentError):
        usdt_to_micro("1E1000000")


def test_regression_trailing_newline_is_not_a_valid_hash_or_address():
    assert not service.TX_HASH_RE.fullmatch("0x" + "a" * 64 + "\n")
    assert not is_valid_address("0x" + "a" * 40 + "\n")
