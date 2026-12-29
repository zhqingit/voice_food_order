from __future__ import annotations

import contextlib
import logging
import re
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable

from app.core.phone import normalize_phone
from app.core.time import utcnow_naive

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.menu_item import MenuItem
from app.models.menu_item_variant import MenuItemVariant
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.promotion import Promotion
from app.models.voice_session import VoiceSession
from app.models.store import Store
from app.services import delivery_service, menu_service, order_payments, order_service, platform_promotions, promotions
from app.schemas.order.order import OrderCreate

logger = logging.getLogger(__name__)


@dataclass
class SessionPromotions:
    """Loaded once per voice session: the store's running promotions and the
    platform promotions this customer qualifies for. Discounts are still
    computed in code every turn, only without re-querying; the payment
    re-checks the platform promotion against the database."""

    store: list[promotions.PromoTerms]
    platform: list[platform_promotions.Eligible]


@dataclass
class VoiceToolContext:
    db_factory: Callable[[], contextlib.AbstractContextManager[Session]]
    store_id: uuid.UUID
    user_id: uuid.UUID | None
    channel: str = "voice"
    order_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    # Caller ID on phone orders, saved on the order so staff can call back.
    customer_phone: str | None = None
    # Phone calls only: set when the caller asked for a person; the call
    # handler hands the line to staff once the bot finishes speaking.
    transfer_requested: bool = False
    # Delivery streets (_street_key) the geocoder couldn't find this session.
    # Resubmitting one is refused so the bot asks for a spelling instead of
    # repeating a misheard street name.
    failed_streets: set[str] = field(default_factory=set)
    # Name read-back gate (time.monotonic() values). The pipeline records when
    # the bot last finished speaking; set_customer_name records when the name
    # was captured. checkout requires the bot to have spoken (the read-back)
    # after the name was captured, plus a pause for the customer to answer.
    name_set_at: float | None = None
    name_confirmed: bool = False
    bot_speech_ended_at: float | None = None
    # Order approval gate. ask_to_place_order arms it; checkout only passes if
    # the very next thing the bot said was that question and the customer's own
    # words after it are an explicit yes. Any change to the order disarms it.
    order_ask_total: Decimal | None = None
    bot_turns_since_ask: int = 0
    bot_speaking: bool = False
    customer_reply: str = ""
    # Loaded on first use (see VoiceToolRouter._promotions).
    session_promotions: SessionPromotions | None = None
    # Phone calls: ask_sms_consent asked the texting question; set_sms_consent
    # only records a yes if the caller's own words after it clearly agree.
    sms_consent_asked: bool = False

    def mark_bot_started_speaking(self) -> None:
        self.bot_speaking = True
        self.bot_turns_since_ask += 1
        self.customer_reply = ""

    def mark_bot_stopped_speaking(self) -> None:
        self.bot_speaking = False
        self.bot_speech_ended_at = time.monotonic()

    def mark_customer_said(self, text: str) -> None:
        if not self.bot_speaking:
            self.customer_reply = f"{self.customer_reply} {text}".strip()

    def arm_order_approval(self, total: Decimal) -> None:
        self.order_ask_total = total
        self.bot_turns_since_ask = 0
        self.customer_reply = ""

    def disarm_order_approval(self) -> None:
        self.order_ask_total = None


# Seconds between the bot finishing the name read-back and checkout. A checkout
# issued in the same model response as the read-back lands within milliseconds;
# one triggered by the customer's "yes" comes seconds later.
_NAME_CONFIRM_MIN_GAP_SECONDS = 1.0

_APPROVAL_RE = re.compile(
    r"\b(yes|yeah|yep|yup|sure|ok|okay|confirm|absolutely|definitely"
    r"|go ahead|place it|place the order|place my order|place order|do it|sounds good|please do)\b"
)
# A reply mentioning any of these is a question or a change of mind, even if it
# also says "yes" ("yes, but add a Coke", "okay, what else do you have").
_NOT_APPROVAL_RE = re.compile(
    r"\b(no|nope|not|dont|wait|hold|stop|cancel|change|add|remove|actually|but|before|maybe"
    r"|what|whats|how|why|where|when|which|who|more|another|else|also)\b"
)
_APPROVAL_ZH = ("是的", "好的", "可以", "确认", "下单", "没问题")
_NOT_APPROVAL_ZH = ("不", "别", "等", "吗", "什么", "还要", "再加", "取消", "？")


# Asked word for word after a phone order is placed. Carriers (A2P 10DLC) need
# a verbal opt-in to say what is sent, how often, the rates, HELP, STOP and
# where the terms are, and to get a clear yes.
SMS_CONSENT_QUESTION = (
    "Can we text this number with updates about this order? It's usually 1 to 5 texts. "
    "Message and data rates may apply. Reply HELP for help or STOP to opt out. "
    "Our terms and privacy policy are at rest-oai.com. Is that okay?"
)


def is_explicit_order_approval(reply: str) -> bool:
    """Whether the customer's own words clearly agree to placing the order."""
    text = (reply or "").strip().lower()
    if not text or "?" in text or any(word in text for word in _NOT_APPROVAL_ZH):
        return False
    normalized = text.replace("'", "").replace("\u2019", "")
    if _NOT_APPROVAL_RE.search(normalized):
        return False
    return bool(_APPROVAL_RE.search(normalized)) or any(word in text for word in _APPROVAL_ZH)

_SPOKEN_WORDS = {
    "n": "North", "s": "South", "e": "East", "w": "West",
    "ne": "Northeast", "nw": "Northwest", "se": "Southeast", "sw": "Southwest",
    "st": "Street", "ave": "Avenue", "blvd": "Boulevard", "rd": "Road", "dr": "Drive",
    "ln": "Lane", "ct": "Court", "pl": "Place", "pkwy": "Parkway", "hwy": "Highway",
    "cir": "Circle", "ter": "Terrace", "trl": "Trail", "sq": "Square",
    "apt": "Apartment", "ste": "Suite", "#": "number",
}
_KEEP_AS_WORD = {w.lower() for w in _SPOKEN_WORDS.values()} | {"way", "loop", "unit", "suite", "apartment"}


def _spell_out(text: str) -> str:
    """Spoken read-back: numbers and street types as words, names letter by letter.

    "540 N Mammoth Way, Chandler, AZ 85225" → "540 North M, A, M, M, O, T, H Way, Chandler".
    """
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return text
    words = []
    for token in parts[0].split():
        key = token.lower().rstrip(".")
        if key in _SPOKEN_WORDS:
            words.append(_SPOKEN_WORDS[key])
        elif key in _KEEP_AS_WORD or not token.isalpha():
            words.append(token)
        else:
            words.append(", ".join(token.upper()))
    spoken = " ".join(words)
    return f"{spoken}, {parts[1]}" if len(parts) > 1 else spoken


def _street_part(address: str) -> str:
    """The house number and street, without city/state/ZIP."""
    return address.split(",")[0].strip()


def _street_key(address: str) -> str:
    """Compare streets loosely: "540 N Mamie Way, Chandler" == "540 North Mamie Way"."""
    words = (token.lower().rstrip(".") for token in _street_part(address).split())
    return " ".join(_SPOKEN_WORDS.get(word, word).lower() for word in words)


_DIGIT_WORDS = "zero one two three four five six seven eight nine".split()


def _spell_phone(number: str) -> str:
    """"+14805551234" → "four eight zero, five five five, one two three four"."""
    digits = number.lstrip("+")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    groups = [digits[:3], digits[3:6], digits[6:]] if len(digits) == 10 else [digits]
    return ", ".join(" ".join(_DIGIT_WORDS[int(d)] for d in group) for group in groups)


class VoiceToolRouter:
    """Router for handling voice tool calls related to food ordering."""

    # Window during which an identical add_item (same menu item + size + note +
    # quantity) is treated as a duplicate retry rather than a new line item.
    # Guards against the pipecat race where a function call is cancelled
    # mid-flight (DB write completes but result never reaches Gemini), and
    # Gemini retries the same tool call several seconds later.
    _DEDUP_WINDOW_SECONDS = 30.0

    def __init__(self, context: VoiceToolContext) -> None:
        self._context = context
        self._recent_adds: dict[tuple, float] = {}

    def _is_duplicate_add(
        self,
        menu_item_id: uuid.UUID,
        variant_key: str,
        note: str | None,
        quantity: int,
    ) -> bool:
        now = time.monotonic()
        for k in list(self._recent_adds):
            if now - self._recent_adds[k] > self._DEDUP_WINDOW_SECONDS:
                del self._recent_adds[k]
        key = (str(menu_item_id), variant_key, note or "", int(quantity))
        return key in self._recent_adds

    def _record_add(
        self,
        menu_item_id: uuid.UUID,
        variant_key: str,
        note: str | None,
        quantity: int,
    ) -> None:
        key = (str(menu_item_id), variant_key, note or "", int(quantity))
        self._recent_adds[key] = time.monotonic()

    # ── private helpers (receive db as argument) ──────────────────────

    def _resolve_variant(
        self,
        db: Session,
        menu_item: MenuItem,
        variant: str | None,
        size: str | None,
    ) -> tuple[MenuItemVariant | None, str | None]:
        """Given a menu_item and an optional ``variant`` (new, free-form name
        like '2 Liter') or legacy ``size`` ('small'|'medium'|'large'), return
        either the resolved variant row or an error message string.

        Returns ``(variant_row, None)`` on success, or ``(None, error_msg)`` on
        failure. When the item has no variants at all, returns ``(None, None)``
        (not an error — the caller can use legacy size handling).
        """
        item_variants = list(menu_item.variants or [])

        if not item_variants:
            # Item has no variants defined. If the caller specified a variant
            # string, that's an error — we don't silently ignore it (that was
            # exactly the doom-loop bug with Coke).
            if variant and variant.strip():
                return None, (
                    f"{menu_item.name} comes in one size only — no '{variant}' option."
                )
            return None, None

        # Item HAS variants. Pick one.
        if variant and variant.strip():
            match = menu_service.find_variant_by_name(
                db, menu_item_id=menu_item.id, name=variant
            )
            if match is None:
                available = ", ".join(v.name for v in item_variants if v.availability)
                return None, (
                    f"{menu_item.name} doesn't have a '{variant}' option. "
                    f"Choose one of: {available}."
                )
            if not match.availability:
                return None, (
                    f"{menu_item.name} {match.name} is currently unavailable."
                )
            return match, None

        # No explicit variant — try the legacy size arg (map to variant name).
        if size and size.strip():
            size_norm = size.strip().lower()
            for v in item_variants:
                if v.name.lower() == size_norm:
                    if not v.availability:
                        return None, (
                            f"{menu_item.name} {v.name} is currently unavailable."
                        )
                    return v, None

        # Default: the variant flagged is_default, or the first available one.
        default = next((v for v in item_variants if v.is_default and v.availability), None)
        if default is not None:
            return default, None
        available_list = [v for v in item_variants if v.availability]
        if not available_list:
            return None, f"{menu_item.name} has no available options right now."
        # Caller provided nothing and no default — ask the bot to pick.
        names = ", ".join(v.name for v in available_list)
        return None, (
            f"{menu_item.name} comes in multiple options ({names}). "
            f"Please ask the customer which one."
        )

    def _find_menu_item_by_name(self, db: Session, name: str) -> MenuItem | None:
        from sqlalchemy import or_

        # Try exact match first (name or alias).
        query = (
            select(MenuItem)
            .where(MenuItem.store_id == self._context.store_id)
            .where(or_(MenuItem.name.ilike(name), MenuItem.alias_name.ilike(name)))
            .limit(1)
        )
        item = db.execute(query).scalar_one_or_none()
        if item is not None:
            return item

        # Fuzzy: check if menu item name is contained in the search string
        # (handles LLM passing "Beijing Beef (北京牛)" for item named "Beijing Beef").
        rows = db.execute(
            select(MenuItem).where(MenuItem.store_id == self._context.store_id)
        ).scalars().all()
        name_lower = name.lower()
        for row in rows:
            if row.name and row.name.lower() in name_lower:
                return row
            if row.alias_name and row.alias_name.lower() in name_lower:
                return row
        return None

    _NOT_EDITABLE = "This order has already been submitted and can't be changed."

    def _get_order(self, db: Session, *, for_update: bool = False) -> Order | None:
        """Load the session's order, scoped to this store and user.

        ``for_update`` takes a row lock so the draft-status check and the
        change that follows happen atomically.
        """
        if self._context.order_id is None:
            return None
        query = select(Order).where(
            Order.id == self._context.order_id,
            Order.store_id == self._context.store_id,
            Order.user_id == self._context.user_id,
        )
        if for_update:
            query = query.with_for_update()
        return db.execute(query).scalar_one_or_none()

    def _ensure_order(self, db: Session) -> Order:
        """Return the locked current order, creating a draft if there is none."""
        order = self._get_order(db, for_update=True)
        if order is not None:
            return order

        payload = OrderCreate(
            store_id=self._context.store_id,
            user_id=self._context.user_id,
            channel=self._context.channel,
            notes=None,
            items=[],
        )
        order = order_service.create_draft_order(db, payload=payload)
        order.customer_phone = self._context.customer_phone
        self._context.order_id = order.id

        if self._context.session_id is not None:
            vs = db.get(VoiceSession, self._context.session_id)
            if vs is not None:
                vs.order_id = order.id

        db.commit()
        return order

    def _promotions(self, db: Session) -> SessionPromotions:
        """The session's promotions, loaded on first use."""
        ctx = self._context
        if ctx.session_promotions is None:
            store = db.get(Store, ctx.store_id)
            day = order_service.today_in_store_tz(store)
            ctx.session_promotions = SessionPromotions(
                store=[
                    promotions.PromoTerms.of(p)
                    for p in promotions.running_for(db, store_id=ctx.store_id, channel=ctx.channel, day=day)
                ],
                platform=platform_promotions.load_eligible(
                    db, user_id=ctx.user_id, store_id=ctx.store_id, channel=ctx.channel, day=day
                ),
            )
        return ctx.session_promotions

    def _recalc(self, db: Session, order: Order) -> None:
        order_service.recalc_totals(db, order=order, store_promotions=self._promotions(db).store)

    def _build_summary(self, db: Session, order: Order) -> dict[str, Any]:
        items = db.execute(select(OrderItem).where(OrderItem.order_id == order.id)).scalars().all()
        summary_items = []
        for item in items:
            menu_item = db.get(MenuItem, item.menu_item_id)
            name = menu_item.name if menu_item else "Unknown item"
            item_data: dict[str, Any] = {
                "order_item_id": str(item.id),
                "menu_item_id": str(item.menu_item_id),
                "name": name,
                "quantity": item.quantity,
                "line_total": float(item.price_snapshot * item.quantity),
            }
            if item.note:
                item_data["note"] = item.note
            if item.variant_name:
                item_data["variant"] = item.variant_name
            summary_items.append(item_data)
        result: dict[str, Any] = {
            "order_id": str(order.id),
            "short_code": order.short_code,
            "status": order.status,
            "subtotal": float(order.subtotal),
            "tax": float(order.tax),
            "total": float(order.total),
            "items": summary_items,
        }
        # Discounts are computed by services/promotions.py, never by the model.
        if order.discount > 0:
            promo = db.get(Promotion, order.promotion_id) if order.promotion_id else None
            result["discount"] = float(order.discount)
            result["promotion"] = promo.name if promo else None
            result["subtotal_after_discount"] = float(order.subtotal - order.discount)
        cached = self._promotions(db)
        upsell = promotions.next_promotion(db, order, running=cached.store)
        if upsell is not None:
            result["next_promotion"] = {
                "name": upsell.name,
                "add_more": float(upsell.add_more),
                "discount": float(upsell.discount),
                "say": f"If you add ${upsell.add_more:.2f} more, you'd get {upsell.name} (${upsell.discount:.2f} off).",
            }
        # Platform promotion for paying online in the app (also computed in code).
        offer = platform_promotions.preview_offer(cached.platform, order)
        if offer is not None:
            result["online_offer"] = {
                "name": offer.promotion.name,
                "discount": float(offer.discount),
                "total_if_paid_online": float(order.total - offer.discount),
                "say": f"If you pay online in the app, you'll save ${offer.discount:.2f} with {offer.promotion.name}.",
            }
        if order.customer_name:
            result["customer_name"] = order.customer_name
        if order.notes:
            result["notes"] = order.notes
        if order.fulfillment_type:
            result["fulfillment_type"] = order.fulfillment_type
        if order.delivery_address:
            result["delivery_address"] = order.delivery_address
        return result

    # ── public methods (each opens its own short-lived session) ───────

    def add_item(
        self,
        *,
        menu_item_id: uuid.UUID | None,
        item_name: str | None,
        quantity: int,
        variant: str | None = None,
        size: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Add an item to the current order.

        ``variant`` is the new, free-form variant name (e.g. "12 Oz Can",
        "2 Liter", "10 inch"). ``size`` is the legacy S/M/L arg — kept for
        back-compat; maps onto a variant row if one matches by name.
        """
        self._context.disarm_order_approval()
        if quantity <= 0:
            return {"ok": False, "message": "Quantity must be at least 1."}

        with self._context.db_factory() as db:
            order = self._ensure_order(db)
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}
            menu_item = None
            if menu_item_id is not None:
                menu_item = order_service.get_menu_item_for_store(
                    db, store_id=self._context.store_id, item_id=menu_item_id
                )
            if menu_item is None and item_name:
                menu_item = self._find_menu_item_by_name(db, item_name)

            if menu_item is None:
                return {"ok": False, "message": "Menu item not found."}

            if not menu_item.availability:
                return {
                    "ok": False,
                    "message": f"Sorry, {menu_item.name} is currently unavailable.",
                }

            variant_row, variant_err = self._resolve_variant(db, menu_item, variant, size)
            if variant_err is not None:
                return {"ok": False, "message": variant_err}

            # Decide price + snapshot of variant name. If the item has variants,
            # variant_row is guaranteed non-None at this point (helper returned
            # an error otherwise). If not, fall back to legacy size-based price.
            if variant_row is not None:
                price = variant_row.price
                variant_name_snapshot: str | None = variant_row.name
                variant_key = variant_row.name.lower()
            else:
                price = menu_item.price_for_size(size)
                variant_name_snapshot = None
                variant_key = (size or "").lower()

            if self._is_duplicate_add(menu_item.id, variant_key, note, quantity):
                logger.warning(
                    "Duplicate add_item within %ss window: %s variant=%s qty=%d note=%s — skipping insert",
                    self._DEDUP_WINDOW_SECONDS,
                    menu_item.name,
                    variant_key or "-",
                    quantity,
                    note or "-",
                )
                return {
                    "ok": True,
                    "message": f"{menu_item.name} is already in the order.",
                    "order": self._build_summary(db, order),
                }

            oi = order_service.create_order_item(
                db,
                order=order,
                menu_item=menu_item,
                quantity=quantity,
                price_override=price,
                note=note,
            )
            if variant_name_snapshot is not None:
                oi.variant_name = variant_name_snapshot
            db.flush()
            self._recalc(db, order)
            db.commit()
            self._record_add(menu_item.id, variant_key, note, quantity)

            variant_label = f" ({variant_name_snapshot})" if variant_name_snapshot else ""
            note_label = f" (note: {note})" if note else ""
            return {
                "ok": True,
                "message": (
                    f"Added {quantity} {menu_item.name}{variant_label} "
                    f"at ${float(price):.2f} each.{note_label}"
                ),
                "order": self._build_summary(db, order),
            }

    def remove_item(
        self,
        *,
        order_item_id: uuid.UUID | None,
        menu_item_id: uuid.UUID | None,
        item_name: str | None,
    ) -> dict[str, Any]:
        self._context.disarm_order_approval()
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            if order is None:
                return {"ok": False, "message": "No active order."}
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}

            item = None
            if order_item_id is not None:
                item = db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id, OrderItem.id == order_item_id)
                ).scalar_one_or_none()
            if item is None and menu_item_id is not None:
                item = db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id, OrderItem.menu_item_id == menu_item_id).limit(1)
                ).scalar_one_or_none()
            if item is None and item_name:
                menu_item = self._find_menu_item_by_name(db, item_name)
                if menu_item is not None:
                    item = db.execute(
                        select(OrderItem).where(OrderItem.order_id == order.id, OrderItem.menu_item_id == menu_item.id).limit(1)
                    ).scalar_one_or_none()

            if item is None:
                return {"ok": False, "message": "Item not found in the order."}

            db.delete(item)
            db.flush()
            self._recalc(db, order)
            db.commit()

            return {
                "ok": True,
                "message": "Removed item.",
                "order": self._build_summary(db, order),
            }

    def get_summary(self) -> dict[str, Any]:
        with self._context.db_factory() as db:
            order = self._get_order(db)
            if order is None:
                return {"ok": True, "message": "Order is empty.", "order": None}
            self._recalc(db, order)
            db.flush()
            return {"ok": True, "message": "Order summary.", "order": self._build_summary(db, order)}

    def set_customer_name(self, *, name: str) -> dict[str, Any]:
        """Record the name for the order and start the read-back gate."""
        self._context.disarm_order_approval()
        clean = " ".join((name or "").split())
        if not clean:
            return {"ok": False, "message": "Name is required."}
        with self._context.db_factory() as db:
            order = self._ensure_order(db)
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}
            order.customer_name = clean
            db.commit()
            self._context.name_set_at = time.monotonic()
            self._context.name_confirmed = False
            return {
                "ok": True,
                "message": (
                    "Name saved. Read it back exactly as read_back, then ask if anything else is needed "
                    "before placing the order. Wait for the customer to answer before calling ask_to_place_order."
                ),
                "read_back": _spell_out(clean),
                "order": self._build_summary(db, order),
            }

    def _name_confirmation_error(self) -> str | None:
        ctx = self._context
        if ctx.name_confirmed:
            return None
        if ctx.name_set_at is None:
            return "No name on the order yet. Ask for the customer's name and call set_customer_name first."
        spoke_after = ctx.bot_speech_ended_at is not None and ctx.bot_speech_ended_at > ctx.name_set_at
        if not spoke_after or time.monotonic() - ctx.bot_speech_ended_at < _NAME_CONFIRM_MIN_GAP_SECONDS:
            return (
                "The customer has not confirmed the name yet. Read the name back, ask if they need anything "
                "else, and wait for their answer before calling ask_to_place_order."
            )
        ctx.name_confirmed = True
        return None

    def _order_not_ready_error(self, db: Session, order: Order | None) -> str | None:
        if order is None:
            return "Order is empty."
        if order.status != "draft":
            return self._NOT_EDITABLE
        has_items = db.execute(
            select(OrderItem.id).where(OrderItem.order_id == order.id).limit(1)
        ).first()
        if has_items is None:
            return "Order is empty. Add items before checkout."
        store = db.get(Store, self._context.store_id)
        minimum = store.min_order_amount if store is not None else None
        if minimum and order.subtotal < minimum:
            short = minimum - order.subtotal
            return (
                f"The store's minimum order is ${minimum:.2f} (before tax and discounts) and this order is "
                f"${order.subtotal:.2f}. Tell the customer they need to add ${short:.2f} more before it can be placed."
            )
        if not order.fulfillment_type:
            return "Pickup or delivery is not set. Ask the customer and call set_fulfillment first."
        # Tool-layer gate: delivery orders MUST have a verbal confirmation
        # (recorded by confirm_delivery_address) before checkout. This is
        # enforced server-side so the bot cannot skip the read-back step
        # even under prompt-instruction pressure.
        if order.fulfillment_type == "delivery" and order.delivery_confirmed_at is None:
            return (
                "Delivery address has not been confirmed by the customer yet. "
                "Read the saved delivery_address back letter-by-letter and, when the customer says yes, "
                "call confirm_delivery_address. Only then continue."
            )
        # Staff need a way to reach a phone customer (their caller ID was hidden).
        if self._context.channel == "phone" and not order.customer_phone:
            return (
                "No callback number for this order. Ask for the best phone number to reach the customer "
                "and call set_callback_number."
            )
        return None

    def _arm_and_ask(self, order: Order, message: str) -> dict[str, Any]:
        self._context.arm_order_approval(order.total)
        return {
            "ok": False,
            "message": f"{message} Say `say` word for word, then stop and wait for the customer's answer.",
            "say": f"Your total is ${order.total:.2f}. Should I place your order now?",
        }

    def ask_to_place_order(self) -> dict[str, Any]:
        """Arm the approval gate; the bot must then ask the returned question."""
        name_error = self._name_confirmation_error()
        if name_error is not None:
            return {"ok": False, "message": name_error}
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            not_ready = self._order_not_ready_error(db, order)
            if not_ready is not None:
                return {"ok": False, "message": not_ready}
            self._recalc(db, order)
            db.commit()
            return {**self._arm_and_ask(order, "Ask the customer now."), "ok": True}

    def _approval_refusal(self, order: Order) -> dict[str, Any] | None:
        """Refuse checkout unless the customer's own words approved this order."""
        ctx = self._context
        # Not armed, or something else was said after the question (so a later
        # "yes" may be answering that instead): the bot has to ask now.
        changed = ctx.order_ask_total is not None and ctx.order_ask_total != order.total
        if ctx.order_ask_total is None or changed or ctx.bot_turns_since_ask > 1:
            name_error = self._name_confirmation_error()
            if name_error is not None:
                return {"ok": False, "message": name_error}
            reason = "The order changed since the customer was asked." if changed else "The customer has not approved the order."
            return self._arm_and_ask(order, reason)
        if ctx.bot_turns_since_ask != 1 or ctx.bot_speaking or not ctx.customer_reply:
            return {
                "ok": False,
                "message": "The customer has not answered yet. Finish asking, then wait for their answer. Do not retry.",
            }
        if not is_explicit_order_approval(ctx.customer_reply):
            reply = ctx.customer_reply
            ctx.disarm_order_approval()
            return {
                "ok": False,
                "message": (
                    f'The customer did not clearly agree (they said: "{reply}"). Do NOT place the order. '
                    "Respond to what they said. When they are ready, call ask_to_place_order."
                ),
            }
        return None

    def checkout(self) -> dict[str, Any]:
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            not_ready = self._order_not_ready_error(db, order)
            if not_ready is not None:
                return {"ok": False, "message": not_ready}

            if order.fulfillment_type == "delivery":
                # Re-check delivery range at checkout — the address may have been
                # edited (or the store may have tightened its radius) after the
                # earlier set_fulfillment call.
                if order.delivery_address:
                    store = db.get(Store, self._context.store_id)
                    range_error, _ = self._check_delivery_range(store, order.delivery_address)
                    if range_error is not None:
                        return range_error

            self._recalc(db, order)
            refusal = self._approval_refusal(order)
            if refusal is not None:
                db.commit()
                return refusal

            order.status = "submitted"
            order_payments.sync_payment_status(db, order)  # a $0 order is already paid
            db.commit()
            self._context.disarm_order_approval()

            return {"ok": True, "message": "Order submitted.", "order": self._build_summary(db, order)}

    def update_item(
        self,
        *,
        order_item_id: uuid.UUID | None = None,
        item_name: str | None = None,
        note: str | None = None,
        quantity: int | None = None,
        variant: str | None = None,
        size: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing order item's note, quantity, or variant.

        Honest about no-ops: if ``variant`` is passed but the menu_item has no
        variants configured, or the variant name doesn't exist, returns
        ``ok=False`` with an explanation so the bot can tell the customer
        instead of silently "succeeding" and re-trying in a loop.
        """
        self._context.disarm_order_approval()
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            if order is None:
                return {"ok": False, "message": "No active order."}
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}

            # Find the order item
            oi = None
            if order_item_id is not None:
                oi = db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id, OrderItem.id == order_item_id)
                ).scalar_one_or_none()
            if oi is None and item_name:
                menu_item = self._find_menu_item_by_name(db, item_name)
                if menu_item is not None:
                    oi = db.execute(
                        select(OrderItem).where(OrderItem.order_id == order.id, OrderItem.menu_item_id == menu_item.id).limit(1)
                    ).scalar_one_or_none()
            if oi is None:
                return {"ok": False, "message": "Item not found in the order."}

            changes: list[str] = []
            if note is not None:
                oi.note = note
                changes.append(f"note: {note}")
            if quantity is not None and quantity > 0:
                oi.quantity = quantity
                changes.append(f"quantity: {quantity}")

            # Variant/size change — resolve via the same helper as add_item
            # so the "single-price item has no sizes" case surfaces as an
            # honest error, not a silent no-op.
            if variant is not None or size is not None:
                menu_item = db.get(MenuItem, oi.menu_item_id)
                if menu_item is None:
                    return {"ok": False, "message": "Underlying menu item not found."}
                variant_row, variant_err = self._resolve_variant(
                    db, menu_item, variant, size
                )
                if variant_err is not None:
                    return {"ok": False, "message": variant_err}
                if variant_row is not None:
                    oi.variant_name = variant_row.name
                    oi.price_snapshot = variant_row.price
                    changes.append(f"option: {variant_row.name}")
                elif size is not None:
                    # Legacy size path (item has no variants at all)
                    oi.price_snapshot = menu_item.price_for_size(size)
                    changes.append(f"size: {size}")

            if not changes:
                return {
                    "ok": True,
                    "message": "Nothing to update.",
                    "order": self._build_summary(db, order),
                }

            self._recalc(db, order)
            db.commit()

            menu_item = db.get(MenuItem, oi.menu_item_id)
            name = menu_item.name if menu_item else "item"
            return {
                "ok": True,
                "message": f"Updated {name}: {', '.join(changes)}.",
                "order": self._build_summary(db, order),
            }

    def update_item_note(self, *, order_item_id: uuid.UUID, note: str) -> dict[str, Any]:
        """Update the note on a specific order item (used by background note verification)."""
        return self.update_item(order_item_id=order_item_id, note=note)

    def set_order_note(self, *, note: str) -> dict[str, Any]:
        self._context.disarm_order_approval()
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            if order is None:
                return {"ok": False, "message": "No active order."}
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}

            order.notes = note
            db.commit()

            return {"ok": True, "message": f"Order note set: {note}", "order": self._build_summary(db, order)}

    def set_fulfillment(self, *, type: str, delivery_address: str | None = None) -> dict[str, Any]:
        self._context.disarm_order_approval()
        t = (type or "").strip().lower()
        if t not in ("pickup", "delivery"):
            return {"ok": False, "message": "type must be 'pickup' or 'delivery'."}
        if t == "delivery":
            addr = (delivery_address or "").strip()
            if not addr:
                return {"ok": False, "message": "Delivery address is required for delivery orders."}
        else:
            addr = None

        with self._context.db_factory() as db:
            # Range check first: it geocodes over the network, which must not
            # happen while the order row is locked.
            if t == "delivery":
                street_key = _street_key(addr)
                if street_key in self._context.failed_streets:
                    return {
                        "ok": False,
                        "reason": delivery_service.REASON_GEOCODE_FAILED,
                        "message": (
                            f'"{_street_part(addr)}" was already checked and does not exist near the store, so you '
                            "misheard the street name. Do NOT submit or say it again. Ask the customer to spell the "
                            "street name letter by letter, then call set_fulfillment using exactly those letters."
                        ),
                    }
                store = db.get(Store, self._context.store_id)
                range_error, canonical = self._check_delivery_range(store, addr)
                if range_error is not None:
                    if range_error.get("reason") == delivery_service.REASON_GEOCODE_FAILED:
                        self._context.failed_streets.add(street_key)
                    return range_error
                # Save Google's spelling of the matched address: it fixes
                # mis-heard street names, and the read-back lets the customer
                # catch a wrong match.
                addr = canonical or addr

            order = self._ensure_order(db)
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}

            # If the address actually changed (including: switching to pickup,
            # or a different delivery address), drop any prior verbal
            # confirmation. The customer must reconfirm.
            prev_addr = (order.delivery_address or "").strip().lower()
            new_addr = (addr or "").strip().lower()
            if t != order.fulfillment_type or prev_addr != new_addr:
                order.delivery_confirmed_at = None

            order.fulfillment_type = t
            order.delivery_address = addr
            db.commit()

            if t == "pickup":
                return {"ok": True, "message": "Fulfillment set to pickup.", "order": self._build_summary(db, order)}
            return {
                "ok": True,
                "message": (
                    f"Fulfillment set to delivery to {addr}. "
                    "Address NOT yet confirmed by the customer — say read_back to them word for word, "
                    "ask if it is correct, and only after they say yes call confirm_delivery_address."
                ),
                "read_back": _spell_out(addr),
                "order": self._build_summary(db, order),
            }

    def set_callback_number(self, *, phone: str) -> dict[str, Any]:
        """Phone orders: the number staff should call back (caller ID is used by default)."""
        try:
            number = normalize_phone(phone)
        except ValueError:
            return {
                "ok": False,
                "message": "That isn't a complete phone number. Ask for the full number including area code.",
            }
        with self._context.db_factory() as db:
            order = self._ensure_order(db)
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}
            order.customer_phone = number
            db.commit()
            self._context.customer_phone = number
            return {
                "ok": True,
                "message": "Callback number saved. Read it back as read_back and ask if it's correct.",
                "read_back": _spell_phone(number),
                "order": self._build_summary(db, order),
            }

    def ask_sms_consent(self) -> dict[str, Any]:
        """Phone calls, after checkout: the texting question the bot must ask word for word."""
        with self._context.db_factory() as db:
            order = self._get_order(db)
            if order is None or order.status == "draft":
                return {"ok": False, "message": "Ask about texts only after the order is placed."}
            if not order.customer_phone:
                return {"ok": False, "message": "There is no number on this order to text. Skip this step."}
        ctx = self._context
        ctx.sms_consent_asked = True
        ctx.customer_reply = ""  # the answer must come after the question
        return {
            "ok": True,
            "message": "Say `say` word for word, then stop and wait for the answer. Then call set_sms_consent.",
            "say": SMS_CONSENT_QUESTION,
        }

    def set_sms_consent(self, *, agreed: bool) -> dict[str, Any]:
        """Phone calls: record the caller's answer to ask_sms_consent on the order."""
        ctx = self._context
        if not ctx.sms_consent_asked:
            return {"ok": False, "message": "Call ask_sms_consent and ask the question first."}
        # A yes counts only if the caller clearly said so after the question.
        consent = bool(agreed) and is_explicit_order_approval(ctx.customer_reply)
        if agreed and not consent and not ctx.customer_reply:
            return {"ok": False, "message": "The caller hasn't answered yet. Wait for their answer, then call again."}
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            if order is None or order.status == "draft":
                return {"ok": False, "message": "No placed order to record this on."}
            order.sms_consent = consent
            order.sms_consent_at = utcnow_naive()
            db.commit()
        ctx.sms_consent_asked = False
        if consent:
            return {"ok": True, "message": "Saved: they agreed to texts.", "say": "Great, we'll text you about this order."}
        if agreed:
            return {
                "ok": True,
                "message": "Their answer wasn't a clear yes, so no texts will be sent. Don't ask again.",
                "say": "No problem, we won't text you. The restaurant will call if anything changes.",
            }
        return {
            "ok": True,
            "message": "Saved: no texts.",
            "say": "No problem, we won't text you. The restaurant will call if anything changes.",
        }

    def transfer_to_staff(self) -> dict[str, Any]:
        """Phone calls: hand the caller to the restaurant's staff after the bot's next line."""
        self._context.transfer_requested = True
        return {
            "ok": True,
            "message": "The call will be transferred right after you speak. Say `say` word for word and nothing else.",
            "say": "Sure, I'll connect you to the restaurant now. One moment.",
        }

    def confirm_delivery_address(self) -> dict[str, Any]:
        """Record that the customer verbally confirmed the saved delivery address.

        Required before checkout for delivery orders. The bot must read the
        saved address back and wait for the customer's "yes" before calling
        this. Any subsequent change to the address (via set_fulfillment or the
        client UI) clears this flag and requires another confirmation.
        """
        self._context.disarm_order_approval()
        with self._context.db_factory() as db:
            order = self._get_order(db, for_update=True)
            if order is None:
                return {"ok": False, "message": "No active order."}
            if order.status != "draft":
                return {"ok": False, "message": self._NOT_EDITABLE}
            if order.fulfillment_type != "delivery":
                return {
                    "ok": False,
                    "message": "Confirmation is only needed for delivery orders.",
                }
            if not (order.delivery_address or "").strip():
                return {
                    "ok": False,
                    "message": "No delivery address has been captured yet. Ask the customer for one and call set_fulfillment first.",
                }
            order.delivery_confirmed_at = utcnow_naive()
            db.commit()
            return {
                "ok": True,
                "message": f"Delivery address confirmed: {order.delivery_address}.",
                "order": self._build_summary(db, order),
            }

    def _check_delivery_range(
        self, store: Store | None, delivery_address: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Run the range check: (failure dict, None) on rejection, else
        (None, canonical address).

        The failure dict mirrors the documented voice contract: a structured
        `reason` so the LLM can phrase a natural response."""
        if store is None:
            return {
                "ok": False,
                "reason": delivery_service.REASON_STORE_NO_LOCATION,
                "message": "This store hasn't configured a delivery area yet.",
            }, None
        check = delivery_service.is_within_delivery_range(store, delivery_address)
        if check.in_range:
            return None, check.formatted_address
        reason = check.reason
        if reason == delivery_service.REASON_OUT_OF_RANGE:
            distance_mi = delivery_service.km_to_miles(check.distance_km)
            radius_mi = delivery_service.km_to_miles(store.delivery_radius_km)
            return {
                "ok": False,
                "reason": reason,
                "distance_miles": round(distance_mi, 1),
                "max_miles": round(radius_mi, 1),
                "message": (
                    f"That address is about {distance_mi:.1f} miles away, but we only "
                    f"deliver within {radius_mi:.1f} miles. Would you like "
                    "pickup instead, or a different address?"
                ),
            }, None
        if reason == delivery_service.REASON_GEOCODE_FAILED:
            return {
                "ok": False,
                "reason": reason,
                "message": (
                    f'No address "{_street_part(delivery_address)}" exists near the store; the street name was '
                    "most likely misheard. Ask the customer to spell the street name letter by letter, then call "
                    "set_fulfillment using exactly those letters. Only ask for the city and ZIP code if they say "
                    "the address is in another town."
                ),
            }, None
        if reason == delivery_service.REASON_STORE_NO_LOCATION:
            return {
                "ok": False,
                "reason": reason,
                "message": "This store hasn't set a delivery location yet. Would you like pickup instead?",
            }, None
        if reason == delivery_service.REASON_STORE_NO_RADIUS:
            return {
                "ok": False,
                "reason": reason,
                "message": "This store hasn't set a delivery radius yet. Would you like pickup instead?",
            }, None
        return {
            "ok": False,
            "reason": reason,
            "message": "I couldn't confirm that delivery address. Would you like pickup instead?",
        }, None
