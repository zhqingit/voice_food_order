from __future__ import annotations

import uuid
from decimal import Decimal
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utcnow_naive
from app.db.base import Base


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        # short_code is unique per (store, calendar day in store's tz). Codes
        # can repeat across days or across stores — only same-day same-store
        # collisions are blocked.
        UniqueConstraint("store_id", "code_day", "short_code", name="uq_orders_store_day_short_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    store_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("stores.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    channel: Mapped[str] = mapped_column(String(32), nullable=False)

    subtotal: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    tax: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))

    customer_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Caller's number (E.164) for phone orders, so the store can call back.
    customer_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Phone orders: whether the caller agreed, when asked on the call, to texts
    # about this order (None = not asked). Texts go out only when True.
    sms_consent: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    sms_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # "pickup" | "delivery" | None (not yet chosen)
    fulfillment_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    delivery_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Timestamp of the customer's verbal confirmation of delivery_address.
    # Cleared automatically whenever delivery_address changes. checkout refuses
    # delivery orders where this is still None — tool-layer enforcement so the
    # bot cannot skip the address-confirmation step.
    delivery_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    # Human-friendly per-day per-store identifier (e.g. "K7M2P").
    short_code: Mapped[str] = mapped_column(String(8), nullable=False)
    code_day: Mapped[date] = mapped_column(Date, nullable=False)

    # Payment tracking — orthogonal to `status`. An order can be submitted but
    # still "unpaid", then flip to "paid" once Stripe confirms the charge.
    payment_status: Mapped[str] = mapped_column(String(16), nullable=False, default="unpaid", server_default="unpaid")
    # Platform commission: the rate (basis points) locked when the order was
    # created, and the amount on the current pre-tax subtotal (see services/commission.py).
    commission_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    commission: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )
    # Store-funded promotion: picked automatically while the order is a draft
    # (the best one it qualifies for), then kept. `discount` comes off the
    # subtotal before tax and commission (see services/promotions.py).
    promotion_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("promotions.id"), nullable=True
    )
    discount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )
    # Platform promotion (funded from our commission), only when paid online:
    # set when a card charge carrying it succeeds (see order_payments). The
    # customer owes total - platform_discount.
    platform_promotion_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("promotions.id"), nullable=True
    )
    platform_discount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )
    # The store invoice that billed this order's commission (paid-at-store
    # orders). Cleared when that invoice is deleted or voided.
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("store_invoices.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Stripe PaymentIntent id (pi_...) for the charge against this order.
    payment_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), default=utcnow_naive)
