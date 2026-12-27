"""مسیر مشتری (از نقشه معمار بیرونی، تطبیق‌یافته با کد): جزئیات فایل، AI محصولی،
فاکتور کپی‌پذیر، تأییدهای پرداخت، تحویل+بازخورد و گزارش قیف (/metrics)."""
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
from database import AiUsage, AnalyticsEvent, Product
from handlers import buy as buy_mod
from handlers import chat as chat_mod
from handlers import keyboards as kb
from handlers import menu as menu_mod
from handlers import panel, purchases, support
from payments import service
from payments.models import Invoice
from payments.networks import Network, Token
from payments.usdt import TRANSFER_TOPIC0, PaymentError
from payments.worker import _send_product

OWNER = 555030
DEPOSIT = "0x" + "ab" * 20
TOKEN_ADDR = "0x55d398326f99059fF775485246999027B3197955"
SENDER = "0x" + "11" * 20
TX = "0x" + "bb" * 32
USDT18 = Token(symbol="USDT", address=TOKEN_ADDR, decimals=18)
BSC = Network(key="bsc", chain_id=56, rpc_url="unused", deposit_address=DEPOSIT,
              confirmations=3, tokens=(USDT18,))
NETS = {"bsc": BSC}


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'journey.db'}")
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    await database.init_db()
    yield factory
    await engine.dispose()


def _state():
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage

    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=42))


def _cb(data: str, user_id: int = 42):
    cb = MagicMock()
    cb.data = data
    cb.from_user = SimpleNamespace(id=user_id)
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.answer = AsyncMock()
    return cb


def _zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("README.txt", "راهنما")
        zf.writestr("data/a.bin", "123")
    return path


async def _add_product(db, tmp_path: Path, *, name: str = "ابزار تست") -> Product:
    zpath = _zip(tmp_path / "p.zip")
    async with db() as s:
        prod = Product(name=name, price=5.0, product_type="digital", price_usdt_micro=5_000_000,
                       active=True, version="1.2", license_text="شخصی",
                       file_path=str(zpath), file_size=zpath.stat().st_size,
                       description="توضیح محصول برای تست مسیر مشتری")
        s.add(prod)
        await s.commit()
        await s.refresh(prod)
        return prod


# ---------- تمیزکاری ورودی و کیبوردها ----------

def test_welcome_mentions_auto_delivery_bsc():
    assert "تحویل خودکار" in menu_mod.WELCOME and "BSC" in menu_mod.WELCOME


def test_buy_keyboard_has_details_and_product_ai():
    rows = buy_mod.buy_keyboard(7).inline_keyboard
    callbacks = [b.callback_data for row in rows for b in row]
    assert callbacks[0] == "buy:7"
    assert "pdet:7" in callbacks and "pai:7" in callbacks


def test_invoice_text_is_copyable_with_exchange_fee_warning():
    inv = SimpleNamespace(expected_micro=9_982_000, tracking_code="PG12345678",
                          expires_at=4_000_000_000)
    product = SimpleNamespace(name="ابزار <تست>")
    text = buy_mod._invoice_text(product, inv, BSC, USDT18)
    assert "<code>9.982000 USDT</code>" in text
    assert f"<code>{DEPOSIT}</code>" in text
    assert "کارمزد" in text and "BSC" in text
    assert "&lt;تست&gt;" in text  # نام محصول escape می‌شود، HTML خراب نمی‌شود


# ---------- جزئیات فایل و AI محصولی ----------

async def test_product_details_lists_real_zip_contents(db, tmp_path):
    prod = await _add_product(db, tmp_path)
    cb = _cb(f"pdet:{prod.id}")
    await buy_mod.on_product_details(cb)
    text = cb.message.answer.await_args.args[0]
    assert "README.txt" in text and "data/a.bin" in text
    assert "SHA-256" in text and "1.2" in text
    async with db() as s:
        n = (await s.execute(select(func.count()).select_from(AnalyticsEvent)
                             .where(AnalyticsEvent.event_name == "product_details"))).scalar_one()
    assert n == 1


async def test_product_ai_sets_context_state(db, tmp_path):
    prod = await _add_product(db, tmp_path)
    cb = _cb(f"pai:{prod.id}")
    state = _state()
    await buy_mod.on_product_ai(cb, state)
    data = await state.get_data()
    assert data.get("ai_product_id") == prod.id
    assert "ابزار تست" in cb.message.answer.await_args.args[0]


async def test_system_prompt_focuses_on_product(db, tmp_path):
    prod = await _add_product(db, tmp_path)
    focused = await chat_mod.build_system_prompt(prod.id)
    assert "تمرکز این گفتگو" in focused and "ابزار تست" in focused
    plain = await chat_mod.build_system_prompt()
    assert "تمرکز این گفتگو" not in plain


# ---------- پرداخت: شمارش تأیید و کسری کارمزد ----------

class FakeRpc:
    def __init__(self, tip: int):
        self.tip = tip
        self.receipts = {}
        self.timestamps = {}

    async def chain_id(self):
        return 56

    async def block_number(self):
        return self.tip

    async def get_receipt(self, tx):
        return self.receipts.get(tx)

    async def get_block_timestamp(self, number):
        return self.timestamps.get(number, 1010)

    async def aclose(self):
        pass


def _log(micro: int) -> dict:
    return {"address": TOKEN_ADDR, "logIndex": "0x0",
            "topics": [TRANSFER_TOPIC0, "0x" + "0" * 24 + SENDER[2:], "0x" + "0" * 24 + DEPOSIT[2:]],
            "data": "0x" + format(micro * 10 ** 12, "064x")}


async def _invoice(db):
    return await service.create_invoice(user_id=42, base_micro=10_000_000, net=BSC,
                                        token=USDT18, now=1000, rand=lambda: 0)


async def test_verify_reports_confirmation_count(db):
    inv = await _invoice(db)
    rpc = FakeRpc(tip=101)
    rpc.receipts[TX] = {"status": "0x1", "blockNumber": hex(99), "logs": [_log(inv.expected_micro)]}
    out = await service.verify_tx_hash(42, inv.id, TX, NETS, rpc_factory=lambda u: rpc, now=1000)
    assert out.state == "detected"
    assert out.confirmations == 3 and out.required_confirmations == 3
    assert "3 از 3 تأیید" in out.message


async def test_underpaid_by_exchange_fee_goes_to_manual_review(db):
    """کسری کارمزد صرافی: فاکتور UNDERPAID می‌شود، تراکنش مصرف می‌شود و PaymentIssue ثبت می‌شود (رد کورکورانه نه)."""
    from payments.models import ConsumedTransfer, PaymentIssue

    inv = await _invoice(db)
    rpc = FakeRpc(tip=101)
    received = inv.expected_micro - 500_000
    rpc.receipts[TX] = {"status": "0x1", "blockNumber": hex(99), "logs": [_log(received)]}
    out = await service.verify_tx_hash(42, inv.id, TX, NETS, rpc_factory=lambda u: rpc, now=1000)
    assert out.state == "underpaid"
    assert "کسری" in out.message
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        consumed = (await s.execute(select(ConsumedTransfer)
                                    .where(ConsumedTransfer.invoice_id == inv.id))).scalars().all()
        issues = (await s.execute(select(PaymentIssue)
                                  .where(PaymentIssue.invoice_id == inv.id))).scalars().all()
    assert row.status == "UNDERPAID" and row.tx_hash == TX and row.block_number == 99
    assert row.underpaid_expires_at == 1000 + 86_400
    assert len(consumed) == 1
    assert len(issues) == 1 and issues[0].reason == "UNDERPAID" and issues[0].status == "OPEN"
    # ارسال دوباره همان هش: idempotent، مصرف دوبل نمی‌شود
    out2 = await service.verify_tx_hash(42, inv.id, TX, NETS, rpc_factory=lambda u: rpc, now=1100)
    assert out2.state == "underpaid"
    async with db() as s:
        consumed2 = (await s.execute(select(ConsumedTransfer)
                                     .where(ConsumedTransfer.invoice_id == inv.id))).scalars().all()
    assert len(consumed2) == 1


# ---------- تحویل + بازخورد ----------

async def test_delivery_caption_has_next_steps_and_feedback(tmp_path):
    zpath = _zip(tmp_path / "p.zip")
    product = SimpleNamespace(name="ابزار", version="1.0", license_text="شخصی",
                              file_path=str(zpath), file_size=zpath.stat().st_size, r2_key=None)
    bot = MagicMock()
    bot.send_document = AsyncMock()
    await _send_product(bot, 42, product, invoice_id=9)
    kwargs = bot.send_document.await_args.kwargs
    assert "قدم بعدی" in kwargs["caption"] and "خریدهای من" in kwargs["caption"]
    callbacks = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert callbacks == ["fb:up:9", "fb:down:9", "guide:9"]


async def test_feedback_recorded_once(db):
    async with db() as s:
        inv = Invoice(user_id=42, product_id=None, network="bsc", token="USDT",
                      deposit_address=DEPOSIT, expected_micro=1_000_000, status="PAID",
                      created_at=1000, expires_at=2000, paid_at=1500, delivered_at=1600)
        s.add(inv)
        await s.commit()
        await s.refresh(inv)
        inv_id = inv.id
    cb = _cb(f"fb:up:{inv_id}")
    await purchases.on_feedback(cb)
    cb2 = _cb(f"fb:down:{inv_id}")
    await purchases.on_feedback(cb2)
    async with db() as s:
        rows = list((await s.execute(select(AnalyticsEvent)
                                     .where(AnalyticsEvent.event_name.like("feedback_%")))).scalars().all())
    assert len(rows) == 1 and rows[0].event_name == "feedback_up"


async def test_support_ticket_created_event_once(db):
    await support.record_buyer_message(42, "خریدار", None, "سلام")
    await support.record_buyer_message(42, "خریدار", None, "پیگیری")
    async with db() as s:
        n = (await s.execute(select(func.count()).select_from(AnalyticsEvent)
                             .where(AnalyticsEvent.event_name == "ticket_created"))).scalar_one()
    assert n == 1


# ---------- گزارش قیف ----------

async def test_metrics_report_funnel(db, monkeypatch):
    now = 2_000_000_000

    async def no_storage():
        return None

    monkeypatch.setattr(panel, "_safe_storage_report", no_storage)
    async with db() as s:
        for name, cnt in [("start", 2), ("product_view", 2), ("invoice_created", 1),
                          ("tx_submitted", 1), ("order_completed", 1), ("ticket_created", 1),
                          ("feedback_up", 1), ("ai_asked", 3)]:
            for _ in range(cnt):
                s.add(AnalyticsEvent(user_id=42, event_name=name, created_at=now - 100))
        s.add(Invoice(user_id=42, product_id=None, network="bsc", token="USDT",
                      deposit_address=DEPOSIT, expected_micro=10_000_000, status="PAID",
                      created_at=now - 100, expires_at=now + 1000, paid_at=now - 90, delivered_at=now - 80))
        s.add(AiUsage(user_id=42, day=1, calls=3, cost_micro=500_000, updated_at=now - 100))
        await s.commit()

    text = await panel.build_metrics_report(now=now)
    assert "North Star" in text and "100.0٪" in text
    assert "هزینه AI: $0.50" in text
    assert "تیکت تازه: 1" in text


async def test_metrics_keyboard_button_exists():
    texts = [b.text for r in kb.panel_keyboard().keyboard for b in r]
    assert kb.BTN_METRICS in texts


# ---------- ویرایش زنده پیام وضعیت + ذخیره شناسه پیام ----------

async def _paid_invoice(db, *, user_id: int = 42, delivered_at: int, status: str = "PAID") -> Invoice:
    async with db() as s:
        inv = Invoice(user_id=user_id, product_id=None, network="bsc", token="USDT",
                      deposit_address=DEPOSIT, expected_micro=1_000_000, status=status,
                      created_at=delivered_at - 1000, expires_at=delivered_at + 1000,
                      paid_at=delivered_at - 100, delivered_at=delivered_at)
        s.add(inv)
        await s.commit()
        await s.refresh(inv)
        return inv


async def test_store_status_message_only_for_detected(db):
    inv = await _paid_invoice(db, delivered_at=1000, status="DETECTED")
    await buy_mod._store_status_message(inv.id, 777)
    async with db() as s:
        row = await s.get(Invoice, inv.id)
    assert row.status_message_id == 777
    # فاکتور PAID: شناسه نباید روی آن بنشیند (فقط پیام انتظارِ خریدارِ تازه‌هش)
    inv2 = await _paid_invoice(db, delivered_at=2000, status="PAID")
    await buy_mod._store_status_message(inv2.id, 888)
    async with db() as s:
        row2 = await s.get(Invoice, inv2.id)
    assert row2.status_message_id is None


async def test_refresh_status_messages_progress_then_final(db):
    from payments import worker

    worker._STATUS_SHOWN.clear()
    inv = await _paid_invoice(db, delivered_at=1000, status="DETECTED")
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        row.block_number = 100
        row.status_message_id = 55
        row.tracking_code = "PGTEST1234"
        await s.commit()
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    report = {"bsc": {"tip": 101}}  # ۲ تأیید از ۳ لازم
    await worker.refresh_status_messages(bot, NETS, report)
    assert bot.edit_message_text.await_count == 1
    text = bot.edit_message_text.await_args.kwargs["text"]
    assert "۲ از ۳ تأیید" not in text and "2 از 3 تأیید" in text  # ارقام لاتین در پیام پرداخت
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 55
    # همان شمارش دوباره ویرایش نمی‌شود (ضد اسپم محدودیت نرخ)
    await worker.refresh_status_messages(bot, NETS, report)
    assert bot.edit_message_text.await_count == 1
    # PAID شد → متن نهایی و پاک‌شدن شناسه
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        row.status = "PAID"
        await s.commit()
    await worker.refresh_status_messages(bot, NETS, {"bsc": {"tip": 105}})
    assert bot.edit_message_text.await_count == 2
    assert "تأیید شد" in bot.edit_message_text.await_args.kwargs["text"]
    async with db() as s:
        row = await s.get(Invoice, inv.id)
    assert row.status_message_id is None


async def test_refresh_status_messages_forbidden_clears_id(db):
    from aiogram.exceptions import TelegramForbiddenError
    from payments import worker

    worker._STATUS_SHOWN.clear()
    inv = await _paid_invoice(db, delivered_at=1000, status="DETECTED")
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        row.block_number = 100
        row.status_message_id = 56
        await s.commit()
    bot = MagicMock()
    bot.edit_message_text = AsyncMock(
        side_effect=TelegramForbiddenError(method=MagicMock(), message="bot was blocked"))
    await worker.refresh_status_messages(bot, NETS, {"bsc": {"tip": 101}})
    async with db() as s:
        row = await s.get(Invoice, inv.id)
    assert row.status_message_id is None


# ---------- پیگیری ۲۴ ساعته ----------

async def test_followup_sent_once_after_24h(db):
    import retention

    now = 2_000_000_000
    await _paid_invoice(db, delivered_at=now - 25 * 3600)
    await _paid_invoice(db, user_id=43, delivered_at=now - 3600)          # تازه: هنوز نه
    await _paid_invoice(db, user_id=44, delivered_at=now - 8 * 86400)     # پیر: دیگر نه
    bot = MagicMock()
    bot.send_message = AsyncMock()
    result = await retention.send_due_followups(bot, now=now)
    assert result["sent"] == 1 and result["due"] == 1 and result["sent72"] == 0
    assert bot.send_message.await_count == 1
    kwargs = bot.send_message.await_args.kwargs
    callbacks = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert any(c.startswith("fb:up:") for c in callbacks) and any(c.startswith("redl:") for c in callbacks)
    # دور دوم: تکراری نمی‌فرستد
    result2 = await retention.send_due_followups(bot, now=now)
    assert result2["due"] == 0 and bot.send_message.await_count == 1


async def test_followup_blocked_is_never_retried(db):
    from aiogram.exceptions import TelegramForbiddenError
    import retention

    now = 2_000_000_000
    await _paid_invoice(db, delivered_at=now - 25 * 3600)
    bot = MagicMock()
    bot.send_message = AsyncMock(
        side_effect=TelegramForbiddenError(method=MagicMock(), message="bot was blocked"))
    result = await retention.send_due_followups(bot, now=now)
    assert result["sent"] == 0 and result["blocked"] == 1 and result["due"] == 1
    async with db() as s:
        n = (await s.execute(select(func.count()).select_from(AnalyticsEvent)
                             .where(AnalyticsEvent.event_name == "follow_up_blocked"))).scalar_one()
    assert n == 1
    bot.send_message = AsyncMock()  # حتی اگر بات دوباره پذیرفته شود، این فاکتور دیگر صف نیست
    result2 = await retention.send_due_followups(bot, now=now)
    assert result2["due"] == 0 and bot.send_message.await_count == 0


# ---------- پرداخت ناقص: هشدار مالک، تأیید/رد دستی ----------

async def _underpaid_invoice(db, tmp_path, *, received_micro: int | None = None):
    from payments.models import ConsumedTransfer  # noqa: F401  (برای خوانایی تست)

    prod = await _add_product(db, tmp_path)
    inv = await service.create_invoice(user_id=42, base_micro=10_000_000, net=BSC, token=USDT18,
                                       product_id=prod.id, now=1000, rand=lambda: 0)
    received = inv.expected_micro - 500_000 if received_micro is None else received_micro
    rpc = FakeRpc(tip=100)
    rpc.receipts[TX] = {"status": "0x1", "blockNumber": hex(99), "logs": [_log(received)]}
    out = await service.verify_tx_hash(42, inv.id, TX, NETS, rpc_factory=lambda u: rpc, now=1000)
    assert out.state == "underpaid"
    return inv, prod


def _bot_mock():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    bot.edit_message_text = AsyncMock()
    bot.send_document = AsyncMock()
    return bot


async def test_owner_alert_gated_by_confirmations_then_approve_delivers(db, tmp_path):
    from payments import worker
    from payments.models import PaymentIssue

    inv, _prod = await _underpaid_invoice(db, tmp_path)
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        row.status_message_id = 77
        await s.commit()
    bot = _bot_mock()
    # ۲ تأیید از ۳ لازم: هنوز هشداری به مالک نمی‌رود (محافظ reorg)
    await worker.handle_underpaid(bot, NETS, {"bsc": {"tip": 100}}, now=2000)
    assert bot.send_message.await_count == 0
    # ۳ تأیید کامل: هشدار می‌رود و دوباره تکرار نمی‌شود
    await worker.handle_underpaid(bot, NETS, {"bsc": {"tip": 101}}, now=2000)
    assert bot.send_message.await_count == 1
    alert_kwargs = bot.send_message.await_args.kwargs
    callbacks = [b.callback_data for r in alert_kwargs["reply_markup"].inline_keyboard for b in r
                 if getattr(b, "callback_data", None)]
    urls = [b.url for r in alert_kwargs["reply_markup"].inline_keyboard for b in r if getattr(b, "url", None)]
    assert f"upa:a:{inv.id}" in callbacks and f"upa:r:{inv.id}" in callbacks
    assert urls and TX in urls[0]
    await worker.handle_underpaid(bot, NETS, {"bsc": {"tip": 101}}, now=2100)
    assert bot.send_message.await_count == 1

    # خریدار عادی نمی‌تواند تصمیم بگیرد
    stranger = _cb(f"upa:a:{inv.id}", user_id=42)
    stranger.message.edit_text = AsyncMock()
    await panel.on_underpaid_decision(stranger)
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "UNDERPAID"

    # مالک تأیید می‌کند → PAID و تحویل از صف عادی ورکر
    cb = _cb(f"upa:a:{inv.id}", user_id=OWNER)
    cb.message.edit_text = AsyncMock()
    cb.bot.edit_message_text = AsyncMock()
    await panel.on_underpaid_decision(cb)
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        issue = (await s.execute(select(PaymentIssue)
                                 .where(PaymentIssue.invoice_id == inv.id))).scalars().one()
    assert row.status == "PAID" and row.paid_at is not None and row.status_message_id is None
    assert issue.status == "RESOLVED"
    delivered = await worker.deliver_paid(bot, now=2200)
    assert delivered == 1 and bot.send_document.await_count == 1
    # دابل‌کلیک مالک بی‌اثر است
    cb2 = _cb(f"upa:a:{inv.id}", user_id=OWNER)
    cb2.message.edit_text = AsyncMock()
    await panel.on_underpaid_decision(cb2)
    async with db() as s:
        assert (await s.get(Invoice, inv.id)).status == "PAID"


async def test_owner_reject_frees_transfer(db, tmp_path):
    from payments.models import ConsumedTransfer, PaymentIssue

    inv, _prod = await _underpaid_invoice(db, tmp_path)
    cb = _cb(f"upa:r:{inv.id}", user_id=OWNER)
    cb.message.edit_text = AsyncMock()
    cb.bot.edit_message_text = AsyncMock()
    await panel.on_underpaid_decision(cb)
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        consumed = (await s.execute(select(ConsumedTransfer)
                                    .where(ConsumedTransfer.invoice_id == inv.id))).scalars().all()
        issue = (await s.execute(select(PaymentIssue)
                                 .where(PaymentIssue.invoice_id == inv.id))).scalars().one()
    assert row.status == "EXPIRED" and consumed == [] and issue.status == "RESOLVED"


async def test_nudge_expiring_once(db):
    from payments import worker

    inv = await _invoice(db)  # created=1000, expires=2800
    bot = _bot_mock()
    await worker.nudge_expiring(bot, now=2700)
    assert bot.send_message.await_count == 1
    assert "<code>" in bot.send_message.await_args.kwargs["text"]
    await worker.nudge_expiring(bot, now=2710)
    assert bot.send_message.await_count == 1  # دوباره نفرستاد


# ---------- راهنمای تحویل و README ----------

def test_extract_readme_text(tmp_path):
    from payments.catalog import extract_readme_text

    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("docs/README.txt", "مرحله اول نصب")
        zf.writestr("bin/app.exe", "x")
    assert extract_readme_text(tmp_path / "a.zip") == "مرحله اول نصب"
    with zipfile.ZipFile(tmp_path / "b.zip", "w") as zf:
        zf.writestr("bin/app.exe", "x")
    assert extract_readme_text(tmp_path / "b.zip") is None
    with zipfile.ZipFile(tmp_path / "c.zip", "w") as zf:
        zf.writestr("README.txt", "x" * 60_000)
    assert extract_readme_text(tmp_path / "c.zip") is None


async def test_guide_handler_owner_only_and_readme(db, tmp_path):
    prod = await _add_product(db, tmp_path)
    async with db() as s:
        prod_row = await s.get(Product, prod.id)
        prod_row.readme_content = "مرحله ۱: برنامه را نصب کنید"
        inv = Invoice(user_id=42, product_id=prod.id, network="bsc", token="USDT",
                      deposit_address=DEPOSIT, expected_micro=5_000_000, status="PAID",
                      created_at=1000, expires_at=2000, paid_at=1500, delivered_at=1600)
        s.add(inv)
        await s.commit()
        await s.refresh(inv)
        inv_id = inv.id
    cb = _cb(f"guide:{inv_id}")
    await purchases.on_guide(cb)
    text = cb.message.answer.await_args.args[0]
    assert "مرحله ۱" in text and "باز کردن" in text
    stranger = _cb(f"guide:{inv_id}", user_id=43)
    await purchases.on_guide(stranger)
    assert stranger.message.answer.await_count == 0


# ---------- نگهداری آمار و پیگیری دوم ----------

async def test_analytics_prune(db):
    import retention

    async with db() as s:
        s.add(AnalyticsEvent(user_id=42, event_name="start", created_at=1000))
        s.add(AnalyticsEvent(user_id=42, event_name="start", created_at=2000))
        await s.commit()
    deleted = await retention.prune_stale_analytics_events(before_ts=1500)
    assert deleted == 1
    async with db() as s:
        n = (await s.execute(select(func.count()).select_from(AnalyticsEvent))).scalar_one()
    assert n == 1


async def test_followup72_conditions(db):
    import retention

    now = 2_000_000_000
    delivered = now - 73 * 3600

    async def seed(user_id: int, *, with_24h: bool, with_feedback: bool = False):
        inv = await _paid_invoice(db, user_id=user_id, delivered_at=delivered)
        async with db() as s:
            if with_24h:
                s.add(AnalyticsEvent(user_id=user_id, event_name="follow_up_sent", invoice_id=inv.id,
                                     created_at=delivered + 24 * 3600))
            if with_feedback:
                s.add(AnalyticsEvent(user_id=user_id, event_name="feedback_up", invoice_id=inv.id,
                                     created_at=delivered + 25 * 3600))
            await s.commit()
        return inv

    await seed(42, with_24h=True)
    await seed(43, with_24h=True, with_feedback=True)
    await seed(44, with_24h=False)
    bot = _bot_mock()
    result = await retention.send_due_followups(bot, now=now)
    assert result["sent72"] == 1
    chats72 = [c.kwargs["chat_id"] for c in bot.send_message.await_args_list
               if "نظر کوتاه" in c.kwargs.get("text", "")]
    assert chats72 == [42]
    result2 = await retention.send_due_followups(bot, now=now)
    assert result2["sent72"] == 0


# ---------- هشدار آستانه‌ای و گزارش هفتگی ----------

async def test_threshold_alert_throttled(db):
    from monitoring import Watchdog
    from database import SupportTicket

    now = 2_000_000_000
    async with db() as s:
        for _ in range(2):
            s.add(SupportTicket(user_id=42, user_name="خریدار", username=None, status="OPEN",
                                created_at=now - 9000, updated_at=now - 8000))
        await s.commit()
    bot = _bot_mock()
    wd = Watchdog(bot, OWNER, started_at=now, interval=30)
    await wd.check_once(now=now)
    ticket_alerts = [c for c in bot.send_message.await_args_list if "تیکت" in str(c.args)]
    assert len(ticket_alerts) == 1
    await wd.check_once(now=now + 60)
    ticket_alerts = [c for c in bot.send_message.await_args_list if "تیکت" in str(c.args)]
    assert len(ticket_alerts) == 1  # خفه‌کننده ۴ ساعته


async def test_weekly_report_decision(db):
    from datetime import UTC, datetime, timedelta

    from timeutil import to_local

    base = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
    while base.weekday() != 5:  # شنبه
        base += timedelta(days=1)
    ts = int(base.timestamp())
    assert await panel._weekly_report_decision(ts) == "silent"
    async with db() as s:
        s.add(Invoice(user_id=42, product_id=None, network="bsc", token="USDT",
                      deposit_address=DEPOSIT, expected_micro=1_000_000, status="PENDING",
                      created_at=ts - 3600, expires_at=ts + 3600))
        await s.commit()
    assert await panel._weekly_report_decision(ts) == "send"
    async with db() as s:
        s.add(AnalyticsEvent(user_id=OWNER, event_name="weekly_report_sent",
                             detail=to_local(ts).date().isoformat(), created_at=ts))
        await s.commit()
    assert await panel._weekly_report_decision(ts) == "skip"
    assert await panel._weekly_report_decision(ts + 86400) == "skip"


def test_ai_frustrated_handoff_keywords():
    assert chat_mod._looks_frustrated("این کلاهبرداری است، پولم را برگردانید!")
    assert not chat_mod._looks_frustrated("قیمت این محصول چند است؟")
    assert chat_mod._handoff_allowed(999001) is True
    assert chat_mod._handoff_allowed(999001) is False


# ---------- آپدیت بزرگ: کاتالوگ، دسته‌ها، مکمل، نظر، کوپن ----------

async def _make_category(db, name: str = "ابزارها", *, sort_order: int = 0, is_active: bool = True):
    from database import Category

    async with db() as s:
        cat = Category(name=name, icon="🛠", sort_order=sort_order, is_active=is_active)
        s.add(cat)
        await s.commit()
        await s.refresh(cat)
        return cat


async def test_catalog_browser_pages_and_product(db, tmp_path):
    cat = await _make_category(db)
    prod = await _add_product(db, tmp_path)
    plain = await _add_product(db, tmp_path, name="محصول بدون دسته")
    async with db() as s:
        row = await s.get(Product, prod.id)
        row.category_id = cat.id
        await s.commit()
    cats, has_none, _hot = await buy_mod._catalog_categories()
    assert [c.id for c, _n in cats] == [cat.id] and cats[0][1] == 1 and has_none is True
    rows, page, pages, total = await buy_mod._catalog_products(str(cat.id), 0)
    assert total == 1 and [r.id for r in rows] == [prod.id]
    rows_all, page_all, _pages_all, total_all = await buy_mod._catalog_products("all", 99)
    assert total_all == 2 and page_all == 0 and len(rows_all) == 2  # clamp صفحه بیرون بازه

    cb = _cb(f"cat:{cat.id}:0")
    cb.bot.edit_message_text = AsyncMock()
    cb.bot.edit_message_media = AsyncMock()
    await buy_mod.on_catalog_page(cb)
    assert cb.bot.edit_message_text.await_count == 1
    kb = cb.bot.edit_message_text.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for r in kb.inline_keyboard for b in r]
    assert f"prod:{prod.id}:{cat.id}:0" in callbacks

    cb2 = _cb(f"prod:{prod.id}:all:0")
    cb2.bot.edit_message_text = AsyncMock()
    cb2.bot.edit_message_media = AsyncMock()
    await buy_mod.on_catalog_product(cb2)
    assert cb2.bot.edit_message_text.await_count == 1
    kb2 = cb2.bot.edit_message_text.await_args.kwargs["reply_markup"]
    callbacks2 = [b.callback_data for r in kb2.inline_keyboard for b in r]
    assert f"buy:{prod.id}" in callbacks2 and "cat:all:0" in callbacks2


async def test_category_admin_move_toggle_and_inactive_hidden(db, tmp_path):
    cat_a = await _make_category(db, "الف", sort_order=10)
    cat_b = await _make_category(db, "ب", sort_order=20)
    await panel._cat_move(cat_b.id, -1)
    rows = await panel._cat_admin_rows()
    assert [r[0] for r in rows] == [cat_b.id, cat_a.id]
    cb = _cb(f"catm:toggle:{cat_a.id}", user_id=OWNER)
    cb.message.edit_text = AsyncMock()
    await panel.on_cat_admin(cb, _state())
    async with db() as s:
        assert (await s.get(type(cat_a), cat_a.id)).is_active is False
    cats, _hn, _hot = await buy_mod._catalog_categories()
    assert all(c.id != cat_a.id for c, _n in cats)
    stranger = _cb(f"catm:toggle:{cat_b.id}", user_id=42)
    stranger.message.edit_text = AsyncMock()
    await panel.on_cat_admin(stranger, _state())
    async with db() as s:
        assert (await s.get(type(cat_b), cat_b.id)).is_active is True


async def test_per_product_metrics_in_report(db, tmp_path):
    prod = await _add_product(db, tmp_path)
    now = 2_000_000_000
    async with db() as s:
        for _ in range(2):
            s.add(AnalyticsEvent(user_id=42, event_name="product_view", product_id=prod.id,
                                 created_at=now - 100))
        s.add(Invoice(user_id=42, product_id=prod.id, network="bsc", token="USDT",
                      deposit_address=DEPOSIT, expected_micro=5_000_000, status="PAID",
                      created_at=now - 90, expires_at=now + 1000, paid_at=now - 80,
                      delivered_at=now - 70))
        await s.commit()

    async def no_storage():
        return None

    import handlers.panel as panel_mod
    orig = panel_mod._safe_storage_report
    panel_mod._safe_storage_report = no_storage
    try:
        text = await panel.build_metrics_report(now=now)
    finally:
        panel_mod._safe_storage_report = orig
    assert "عملکرد محصولات" in text and "ابزار تست" in text and "✅ 1" in text


async def test_related_products_admin_and_buyer_view(db, tmp_path):
    from handlers import owner as owner_mod

    prod = await _add_product(db, tmp_path, name="محصول اصلی")
    rel = await _add_product(db, tmp_path, name="محصول مکمل")
    text, _kb = await owner_mod._related_view(prod.id)
    assert "هنوز مکملی وصل نشده" in text
    cb = _cb(f"relm:addone:{prod.id}:{rel.id}", user_id=OWNER)
    cb.message.edit_text = AsyncMock()
    await owner_mod.on_related_admin(cb)
    text2, _kb2 = await owner_mod._related_view(prod.id)
    assert "محصول مکمل" in text2
    buyer_cb = _cb(f"rel:{prod.id}")
    await buy_mod.on_related_products(buyer_cb)
    assert buyer_cb.message.answer.await_count >= 2  # سرخط + کارت مکمل
    cb_rm = _cb(f"relm:rm:{prod.id}:{rel.id}", user_id=OWNER)
    cb_rm.message.edit_text = AsyncMock()
    await owner_mod.on_related_admin(cb_rm)
    text3, _kb3 = await owner_mod._related_view(prod.id)
    assert "هنوز مکملی وصل نشده" in text3


async def test_review_moderation_lifecycle(db, tmp_path):
    from database import ProductReview

    prod = await _add_product(db, tmp_path)
    inv = await _paid_invoice(db, delivered_at=1000)
    async with db() as s:
        row = await s.get(Invoice, inv.id)
        row.product_id = prod.id
        row.user_id = 42
        s.add(AnalyticsEvent(user_id=42, event_name="testimonial", product_id=prod.id,
                             invoice_id=inv.id, detail="عالی بود، ممنون", created_at=1100))
        await s.commit()
    cb = _cb(f"tmok:{inv.id}")
    cb.bot.send_message = AsyncMock()
    await purchases.on_testimonial_consent(cb)
    assert cb.bot.send_message.await_count == 1  # خبر مالک
    async with db() as s:
        review = (await s.execute(select(ProductReview)
                                  .where(ProductReview.product_id == prod.id))).scalars().one()
    assert review.status == "PENDING" and review.comment == "عالی بود، ممنون"
    # قبل از تأیید مالک نمایش داده نمی‌شود
    rev_cb = _cb(f"rev:{prod.id}")
    await buy_mod.on_product_reviews(rev_cb)
    assert rev_cb.message.answer.await_count == 0
    # تأیید مالک
    mod_cb = _cb(f"revmod:a:{review.id}", user_id=OWNER)
    mod_cb.message.edit_text = AsyncMock()
    await panel.on_review_moderation(mod_cb)
    async with db() as s:
        assert (await s.get(ProductReview, review.id)).status == "APPROVED"
    rev_cb2 = _cb(f"rev:{prod.id}")
    await buy_mod.on_product_reviews(rev_cb2)
    assert "عالی بود" in rev_cb2.message.answer.await_args.args[0]


async def _make_coupon(db, code: str, dtype: str, value: int, *, max_uses=None):
    from payments.models import Coupon

    async with db() as s:
        coupon = Coupon(code=code, discount_type=dtype, discount_value=value,
                        max_uses=max_uses, used_count=0, expires_at=None,
                        is_active=True, created_at=1000)
        s.add(coupon)
        await s.commit()
        await s.refresh(coupon)
        return coupon


async def test_coupon_floor_once_and_redemption_on_paid(db):
    from payments.models import CouponRedemption

    coupon = await _make_coupon(db, "SAVE20", "PERCENT", 20)
    ok = await service.validate_coupon("save20", 42, 5_000_000, now=2000)
    assert ok.id == coupon.id
    assert service.coupon_discount_micro(5_000_000, coupon) == 1_000_000
    # کف قیمت: ۹۰٪ تخفیف روی ۴ تتر می‌شود ۰٫۴ تتر < ۰٫۵ → رد
    big = await _make_coupon(db, "BIG90", "PERCENT", 90)
    with __import__("pytest").raises(Exception, match="حد نصاب"):
        await service.validate_coupon("BIG90", 42, 4_000_000, now=2000)

    inv = await service.create_invoice(
        user_id=42, base_micro=5_000_000 - 1_000_000, net=BSC, token=USDT18,
        now=1000, rand=lambda: 0, coupon_id=coupon.id, discount_micro=1_000_000)
    async with db() as s:
        n = (await s.execute(select(func.count()).select_from(CouponRedemption))).scalar_one()
    assert n == 0  # روی PENDING مصرف ثبت نمی‌شود
    rpc = FakeRpc(tip=101)
    rpc.receipts[TX] = {"status": "0x1", "blockNumber": hex(99), "logs": [_log(inv.expected_micro)]}
    out = await service.verify_tx_hash(42, inv.id, TX, NETS, rpc_factory=lambda u: rpc, now=1000)
    assert out.state == "detected"
    report = await service.settle_tick(BSC, rpc, now=1200)
    assert report["paid"] == [inv.id]
    async with db() as s:
        redemptions = list((await s.execute(select(CouponRedemption))).scalars().all())
        cpn = await s.get(type(coupon), coupon.id)
    assert len(redemptions) == 1 and cpn.used_count == 1
    # هر کاربر برای هر کوپن فقط یک خرید PAID
    with __import__("pytest").raises(Exception, match="قبلاً از این کد"):
        await service.validate_coupon("SAVE20", 42, 5_000_000, now=2000)


async def test_coupon_max_uses_counts_open_invoices(db):
    coupon = await _make_coupon(db, "ONLY1", "PERCENT", 10, max_uses=1)
    await service.create_invoice(user_id=43, base_micro=4_500_000, net=BSC, token=USDT18,
                                 now=1000, rand=lambda: 0, coupon_id=coupon.id,
                                 discount_micro=500_000)
    with __import__("pytest").raises(Exception, match="ظرفیت"):
        await service.validate_coupon("ONLY1", 44, 5_000_000, now=2000)


def test_invoice_text_coupon_lines():
    from types import SimpleNamespace as NS

    coupon = NS(code="SAVE20", discount_type="PERCENT", discount_value=20)
    inv = NS(expected_micro=3_990_000, tracking_code="PGTEST1234",
             expires_at=4_000_000_000, discount_micro=1_000_000)
    product = NS(name="ابزار تست")
    text = buy_mod._invoice_text(product, inv, BSC, USDT18, coupon=coupon, base_micro=5_000_000)
    assert "SAVE20" in text and "20٪" in text
    assert "5.000000" in text and "1.000000" in text


async def _fake_message(text: str, user_id: int = OWNER):
    msg = MagicMock()
    msg.text = text
    msg.from_user = SimpleNamespace(id=user_id)
    msg.answer = AsyncMock()
    return msg


async def test_coupon_admin_wizard(db):
    from payments.models import Coupon

    state = _state()
    cb = _cb("cpn:new", user_id=OWNER)
    await panel.on_coupon_admin(cb, state)
    assert await state.get_state() == panel.CpnAdmin.waiting_code.state
    await panel.on_cpn_code(await _fake_message("spring20"), state)
    assert await state.get_state() == panel.CpnAdmin.waiting_type.state
    cb_type = _cb("cpn:type:P", user_id=OWNER)
    cb_type.message.answer = AsyncMock()
    await panel.on_coupon_admin(cb_type, state)
    assert await state.get_state() == panel.CpnAdmin.waiting_value.state
    await panel.on_cpn_value(await _fake_message("20"), state)
    await panel.on_cpn_max(await _fake_message("0"), state)
    await panel.on_cpn_expiry(await _fake_message("0"), state)
    cb_confirm = _cb("cpn:confirm", user_id=OWNER)
    cb_confirm.message.answer = AsyncMock()
    await panel.on_coupon_admin(cb_confirm, state)
    async with db() as s:
        coupon = (await s.execute(select(Coupon).where(Coupon.code == "SPRING20"))).scalars().one()
    assert coupon.discount_type == "PERCENT" and coupon.discount_value == 20
    assert coupon.max_uses is None and coupon.expires_at is None and coupon.is_active is True


# ---------- فاز C: پیام همگانی و اطلاع آپدیت نسخه ----------

def _forbidden_error():
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    return TelegramForbiddenError(
        method=SendMessage(chat_id=1, text="x"), message="bot was blocked by the user")


class _FakeBot:
    def __init__(self, forbidden=(), retry_once=()):
        self.calls: list = []
        self.forbidden = set(forbidden)
        self.retry_once = set(retry_once)
        self._retried: set = set()

    async def send_message(self, chat_id, text, **kwargs):
        if chat_id in self.retry_once and chat_id not in self._retried:
            self._retried.add(chat_id)
            exc = Exception("Too Many Requests: retry after 0")
            exc.retry_after = 0
            raise exc
        if chat_id in self.forbidden:
            raise _forbidden_error()
        self.calls.append((chat_id, text, kwargs))
        return MagicMock()


async def test_broadcast_buyers_audience_and_processing(db):
    from broadcasting import create_campaign, opt_out_user, process_campaigns
    from database import BroadcastCampaign, BroadcastDelivery

    await _paid_invoice(db, user_id=42, delivered_at=1000)
    await _paid_invoice(db, user_id=43, delivered_at=1100)
    await _paid_invoice(db, user_id=44, delivered_at=1200, status="PENDING")  # خرید نکرده → بیرون
    await _paid_invoice(db, user_id=45, delivered_at=1300)
    await opt_out_user(45, now=2000)  # opt-out → از اسنپ‌شات کنار
    camp = await create_campaign("سلام به خریداران", "buyers", created_by=OWNER, now=2000)
    assert camp.total_count == 2
    bot = _FakeBot()
    summary = await process_campaigns(bot, now=2100, interval=0)
    assert summary["sent"] == 2 and summary["campaigns"] == 1
    recipients = sorted(c for c, _t, _k in bot.calls if c != OWNER)
    assert recipients == [42, 43]
    assert any(c == OWNER and "تمام شد" in t for c, t, _k in bot.calls)  # خبر پایان به مالک
    kb = [k for c, _t, k in bot.calls if c == 42][0]["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "bcopt:1"  # دکمه عدم دریافت پای هر پیام
    async with db() as s:
        row = await s.get(BroadcastCampaign, camp.id)
        dels = list((await s.execute(select(BroadcastDelivery))).scalars().all())
    assert row.status == "DONE" and row.sent_count == 2
    assert {d.status for d in dels} == {"SENT"}


async def test_broadcast_forbidden_and_retry_after(db):
    from broadcasting import create_campaign, process_campaigns
    from database import BroadcastDelivery, MarketingOptOut

    await _paid_invoice(db, user_id=42, delivered_at=1000)
    await _paid_invoice(db, user_id=43, delivered_at=1100)
    await _paid_invoice(db, user_id=44, delivered_at=1200)
    await create_campaign("پیام", "buyers", created_by=OWNER, now=2000)
    bot = _FakeBot(forbidden={43}, retry_once={44})
    summary = await process_campaigns(bot, now=2100, interval=0, notify_owner=False)
    assert summary["sent"] == 2 and summary["blocked"] == 1
    async with db() as s:
        dels = {d.user_id: d for d in (await s.execute(select(BroadcastDelivery))).scalars().all()}
        opt = await s.get(MarketingOptOut, 43)
    assert dels[43].status == "BLOCKED" and opt is not None  # بلاک → opt-out دائمی
    assert dels[44].status == "SENT"  # RetryAfter → تلاش دوباره موفق
    assert sorted(c for c, _t, _k in bot.calls) == [42, 44]


async def test_broadcast_optout_callback_and_skip(db):
    from broadcasting import audience_user_ids, create_campaign, process_campaigns
    from database import BroadcastDelivery

    await _paid_invoice(db, user_id=42, delivered_at=1000)
    await _paid_invoice(db, user_id=43, delivered_at=1100)
    await create_campaign("پیام", "buyers", created_by=OWNER, now=2000)
    cb = _cb("bcopt:1", user_id=42)
    await panel.on_broadcast_optout(cb)
    assert await audience_user_ids("buyers") == [43]
    bot = _FakeBot()
    summary = await process_campaigns(bot, now=2100, interval=0, notify_owner=False)
    assert summary["skipped"] == 1 and summary["sent"] == 1
    async with db() as s:
        dels = {d.user_id: d.status
                for d in (await s.execute(select(BroadcastDelivery))).scalars().all()}
    assert dels[42] == "SKIPPED" and dels[43] == "SENT"
    assert [c for c, _t, _k in bot.calls] == [43]


async def test_version_update_campaign_flow(db, tmp_path):
    from broadcasting import process_campaigns
    from database import BroadcastCampaign, BroadcastDelivery
    from handlers import owner as owner_mod

    prod = await _add_product(db, tmp_path, name="ابزار نسخه‌دار")  # version در _add_product برابر 1.2
    other = await _add_product(db, tmp_path, name="محصول دیگر")
    inv1 = await _paid_invoice(db, user_id=42, delivered_at=1000)
    inv2 = await _paid_invoice(db, user_id=43, delivered_at=1100)
    async with db() as s:
        r1 = await s.get(Invoice, inv1.id)
        r1.product_id = prod.id
        r2 = await s.get(Invoice, inv2.id)
        r2.product_id = other.id
        await s.commit()
    cb = _cb(f"pm:{prod.id}:vupdate", user_id=OWNER)
    await owner_mod.on_manage(cb, _state())
    prompt_text = cb.message.answer.await_args.args[0]
    assert "خریداران گذشته: 1 نفر" in prompt_text  # فقط خریدار همین محصول
    cb_ok = _cb(f"vu:confirm:{prod.id}", user_id=OWNER)
    cb_ok.message.edit_text = AsyncMock(side_effect=Exception("no edit"))
    await owner_mod.on_version_update(cb_ok)
    async with db() as s:
        camp = (await s.execute(select(BroadcastCampaign))).scalars().one()
        dels = list((await s.execute(select(BroadcastDelivery))).scalars().all())
    assert camp.kind == "version_update" and camp.product_id == prod.id and camp.total_count == 1
    assert [d.user_id for d in dels] == [42]
    bot = _FakeBot()
    await process_campaigns(bot, now=2100, interval=0, notify_owner=False)
    sent_text = bot.calls[0][1]
    assert "ابزار نسخه‌دار" in sent_text and "1.2" in sent_text
    assert "خریدهای من" in sent_text and "رایگان" in sent_text


async def test_broadcast_admin_fsm_flow(db):
    from database import BroadcastCampaign, BroadcastDelivery

    await _paid_invoice(db, user_id=42, delivered_at=1000)
    state = _state()
    await panel.cmd_broadcast(await _fake_message(panel.BTN_BROADCAST), state)
    cb = _cb("bc:new", user_id=OWNER)
    await panel.on_broadcast_admin(cb, state)
    assert await state.get_state() == panel.BcastAdmin.waiting_text.state
    await panel.on_bc_text(await _fake_message("تخفیف هفته آینده!"), state)
    assert await state.get_state() == panel.BcastAdmin.waiting_confirm.state
    cb_aud = _cb("bc:aud:buyers", user_id=OWNER)
    cb_aud.message.edit_text = AsyncMock()
    await panel.on_broadcast_admin(cb_aud, state)
    cb_confirm = _cb("bc:confirm", user_id=OWNER)
    cb_confirm.message.edit_text = AsyncMock()
    await panel.on_broadcast_admin(cb_confirm, state)
    async with db() as s:
        camp = (await s.execute(select(BroadcastCampaign))).scalars().one()
        dels = list((await s.execute(select(BroadcastDelivery))).scalars().all())
    assert camp.text == "تخفیف هفته آینده!" and camp.audience == "buyers"
    assert camp.status == "QUEUED"
    assert [d.user_id for d in dels] == [42]
    assert await state.get_state() is None
