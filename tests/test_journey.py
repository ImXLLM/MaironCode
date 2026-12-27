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
