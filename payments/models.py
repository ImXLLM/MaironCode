"""جدول‌های پرداخت USDT. همان Base دیتابیس فروشگاه را استفاده می‌کنند."""
from sqlalchemy import BigInteger, Boolean, Column, Index, Integer, PrimaryKeyConstraint, String, Text, text

from database import Base


class Invoice(Base):
    """یک صورتحساب پرداخت: یک مبلغ یکتا روی یک (شبکه، توکن، آدرس)."""

    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, nullable=False, index=True)  # آیدی تلگرام؛ بزرگ‌تر از int32
    product_id = Column(Integer, nullable=True)
    network = Column(String(16), nullable=False, index=True)       # مثل "bsc"
    token = Column(String(16), nullable=False)                     # مثل "USDT"
    deposit_address = Column(String(42), nullable=False, index=True)
    expected_micro = Column(BigInteger, nullable=False)
    # PENDING -> DETECTED (تراکنش دیده شد) -> PAID (تأییدها کافی است)
    # PENDING -> EXPIRED (مهلت تمام شد)
    status = Column(String(12), nullable=False, default="PENDING", index=True)
    tx_hash = Column(String(66), nullable=True)
    block_number = Column(BigInteger, nullable=True)
    # پرداخت ناقص (UNDERPAID): مهلت یادآوری بررسی دستی مالک؛ بعد از آن فقط یادآوری تکرار می‌شود، فاکتور خودکار رد نمی‌شود.
    underpaid_expires_at = Column(BigInteger, nullable=True)
    # پیام «در انتظار تأیید» (پیام خودِ بات در چت خریدار) که بعد از ثبت هش ذخیره می‌شود؛
    # ورکر همان را زنده با شمارش تأییدها ویرایش می‌کند و در PAID پاکش می‌کند. NULL = بدون پیام وضعیت.
    status_message_id = Column(BigInteger, nullable=True)
    # کوپن اعمال‌شده روی این فاکتور (NULL = بدون کوپن). discount_micro = اسنپ‌شات مبلغ تخفیف (قبل از جیتر).
    coupon_id = Column(Integer, nullable=True, index=True)
    discount_micro = Column(BigInteger, nullable=True)
    reorg_strikes = Column(Integer, nullable=False, default=0, server_default="0")  # بررسی‌های پیاپی بی‌نتیجه
    tracking_code = Column(String(16), nullable=True, unique=True)  # کد پیگیری که خریدار در گزارش مشکل می‌فرستد
    created_at = Column(BigInteger, nullable=False)
    expires_at = Column(BigInteger, nullable=False)
    paid_at = Column(BigInteger, nullable=True)  # زمان تأیید شبکه؛ گزارش فروش بر اساس این زمان است
    # ---- تحویل فایل بعد از PAID ----
    delivered_at = Column(BigInteger, nullable=True)
    delivery_claimed_at = Column(BigInteger, nullable=True)  # صف تحویل: قبل از ارسال ثبت می‌شود
    delivery_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    delivery_error = Column(Text, nullable=True)

    # ایندکس‌های جزئی برای مسیرهای داغ حلقه پرداخت (هر ۱۵ ثانیه):
    # فقط زیرمجموعه‌های کوچک و گذرا ایندکس می‌شوند، نه کل جدول.
    # - pending_expiry: service._expire (PENDING هایی که مهلتشان گذشته)
    # - undelivered: صف تحویل worker و قرنطینه (PAID هایی که delivered_at ندارند)؛
    #   بدون این ایندکس، _due_ids هر تیک روی همه ردیف‌های PAID اسکن می‌کرد.
    __table_args__ = (
        Index(
            "ix_invoices_pending_expiry", "expires_at",
            postgresql_where=text("status = 'PENDING'"),
            sqlite_where=text("status = 'PENDING'"),
        ),
        Index(
            "ix_invoices_undelivered", "status", "id",
            postgresql_where=text("status = 'PAID' AND delivered_at IS NULL"),
            sqlite_where=text("status = 'PAID' AND delivered_at IS NULL"),
        ),
    )


class PaymentIssue(Base):
    """گزارش مشکل پرداخت: خریدار با کد پیگیری و هش تراکنش، مشکل را ثبت می‌کند.

    وضعیت فاکتور را تغییر نمی‌دهد؛ فقط تشخیص را ثبت و مالک را خبر می‌کند.
    """
    __tablename__ = "payment_issues"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tracking_code = Column(String(16), nullable=False, unique=True)
    user_id = Column(BigInteger, nullable=False, index=True)
    invoice_id = Column(Integer, nullable=True, index=True)
    tx_hash = Column(String(66), nullable=True)
    reason = Column(String(24), nullable=False)
    detail = Column(Text, nullable=False)
    status = Column(String(10), nullable=False, default="OPEN")   # OPEN / RESOLVED
    created_at = Column(BigInteger, nullable=False)


class WorkerHeartbeat(Base):
    """ضربان حلقه‌ی پرداخت: آخرین اجرا و آخرین اجرای بدون خطا."""
    __tablename__ = "worker_heartbeats"

    name = Column(String(32), primary_key=True)
    last_beat = Column(BigInteger, nullable=False)
    last_ok = Column(BigInteger, nullable=True)
    last_error = Column(Text, nullable=True)


class ConsumedTransfer(Base):
    """هر لاگ Transfer در هر شبکه فقط یک بار پردازش می‌شود."""

    __tablename__ = "consumed_transfers"
    __table_args__ = (PrimaryKeyConstraint("chain_id", "tx_hash", "log_index"),)

    chain_id = Column(Integer, nullable=False)
    tx_hash = Column(String(66), nullable=False)
    log_index = Column(Integer, nullable=False)
    token = Column(String(16), nullable=False)
    to_address = Column(String(42), nullable=False)
    amount_raw = Column(String(80), nullable=False)   # مقدار خام، به‌صورت رشته برای دقت کامل
    block_number = Column(BigInteger, nullable=False)
    # None یعنی به هیچ سفارشی وصل نشد و باید دستی بررسی شود
    invoice_id = Column(Integer, nullable=True)


class ScanState(Base):
    """آخرین بلاکی که برای هر شبکه اسکن شده (بعد از ری‌استارت ادامه می‌دهد)."""

    __tablename__ = "scan_state"

    chain_id = Column(Integer, primary_key=True)
    last_block = Column(BigInteger, nullable=False)


class InvoiceEvent(Base):
    """تاریخچه‌ی هر صورتحساب: هر تغییر مهم یک ردیف است و هرگز ویرایش یا حذف نمی‌شود."""
    __tablename__ = "invoice_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    invoice_id = Column(Integer, nullable=False, index=True)
    at = Column(BigInteger, nullable=False)
    kind = Column(String(24), nullable=False)
    detail = Column(Text, nullable=False, default="")


class Coupon(Base):
    """کد تخفیف دستی مالک. نوع PERCENT: discount_value درصد صحیح (۱..۹۰)؛ نوع FIXED: میکرو-USDT."""

    __tablename__ = "coupons"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(30), nullable=False, unique=True, index=True)
    discount_type = Column(String(10), nullable=False)  # PERCENT / FIXED
    discount_value = Column(BigInteger, nullable=False)
    max_uses = Column(Integer, nullable=True)  # NULL = نامحدود
    used_count = Column(Integer, nullable=False, default=0, server_default="0")
    expires_at = Column(BigInteger, nullable=True)  # یونیکس؛ NULL = بدون انقضا
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at = Column(BigInteger, nullable=False)


class CouponRedemption(Base):
    """مصرف قطعی کوپن؛ فقط وقتی فاکتور PAID می‌شود ساخته می‌شود (PENDING سهمیه را نمی‌سوزاند)."""

    __tablename__ = "coupon_redemptions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    coupon_id = Column(Integer, nullable=False, index=True)
    user_id = Column(BigInteger, nullable=False, index=True)
    invoice_id = Column(Integer, nullable=False, unique=True)
    created_at = Column(BigInteger, nullable=False)
