"""جدول‌های پرداخت USDT. همان Base دیتابیس فروشگاه را استفاده می‌کنند."""
from sqlalchemy import BigInteger, Column, Integer, PrimaryKeyConstraint, String, Text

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
    reorg_strikes = Column(Integer, nullable=False, default=0, server_default="0")  # بررسی‌های پیاپی بی‌نتیجه
    created_at = Column(BigInteger, nullable=False)
    expires_at = Column(BigInteger, nullable=False)
    # ---- تحویل فایل بعد از PAID ----
    delivered_at = Column(BigInteger, nullable=True)
    delivery_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    delivery_error = Column(Text, nullable=True)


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
