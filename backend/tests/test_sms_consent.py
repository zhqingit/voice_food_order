import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.order import Order
from app.models.store import Store
from app.voice.prompts import PhoneCallInfo, build_system_prompt
from app.voice.tool_router import SMS_CONSENT_QUESTION, VoiceToolContext, VoiceToolRouter
from app.voice.tools import build_voice_tools_schema


@pytest.fixture()
def call(session_factory, db_factory):
    """A phone call whose order was just placed."""
    with session_factory() as db:
        store = Store(name="Hot Wok", email="wok@example.com", password_hash="x")
        db.add(store)
        db.flush()
        order = Order(
            store_id=store.id, status="submitted", channel="phone", short_code="ABC12", code_day=date(2026, 12, 28),
            subtotal=Decimal("10.00"), tax=Decimal("0"), total=Decimal("10.00"), customer_phone="+14805550000",
        )
        db.add(order)
        db.commit()
        order_id = order.id
        ctx = VoiceToolContext(
            db_factory=db_factory, store_id=store.id, user_id=None, channel="phone",
            order_id=order_id, customer_phone="+14805550000",
        )
    return {"router": VoiceToolRouter(ctx), "order": order_id}


def _consent(session_factory, order_id):
    with session_factory() as db:
        o = db.get(Order, order_id)
        return o.sms_consent, o.sms_consent_at is not None


def test_the_caller_is_asked_the_carrier_required_question(call):
    r = call["router"].ask_sms_consent()

    assert r["ok"] and r["say"] == SMS_CONSENT_QUESTION
    for required in ("1 to 5 texts", "Message and data rates may apply", "HELP", "STOP", "rest-oai.com", "Is that okay?"):
        assert required in r["say"]


def test_a_clear_yes_is_recorded(session_factory, call):
    router = call["router"]
    router.ask_sms_consent()
    router._context.mark_customer_said("Yes, that's fine")

    assert router.set_sms_consent(agreed=True)["say"] == "Great, we'll text you about this order."
    assert _consent(session_factory, call["order"]) == (True, True)


def test_an_unclear_answer_counts_as_no(session_factory, call):
    router = call["router"]
    router.ask_sms_consent()
    router._context.mark_customer_said("what do you mean")

    router.set_sms_consent(agreed=True)  # the model thought it was a yes

    assert _consent(session_factory, call["order"]) == (False, True)


def test_a_no_is_recorded(session_factory, call):
    router = call["router"]
    router.ask_sms_consent()
    router._context.mark_customer_said("no thanks")

    router.set_sms_consent(agreed=False)

    assert _consent(session_factory, call["order"]) == (False, True)


def test_consent_needs_the_question_first_and_a_placed_order(session_factory, call):
    router = call["router"]
    assert router.set_sms_consent(agreed=True)["ok"] is False  # never asked

    with session_factory() as db:
        db.get(Order, call["order"]).status = "draft"
        db.commit()
    assert router.ask_sms_consent()["ok"] is False  # not placed yet
    assert _consent(session_factory, call["order"]) == (None, False)


def test_only_phone_calls_get_the_texting_tools_and_instructions():
    names = lambda tools: {d["name"] for d in tools[0]["function_declarations"]}  # noqa: E731

    assert {"ask_sms_consent", "set_sms_consent"} <= names(build_voice_tools_schema(phone=True))
    assert not {"ask_sms_consent", "set_sms_consent"} & names(build_voice_tools_schema(phone=False))
    assert "ask_sms_consent" in build_system_prompt(store_name="x", phone=PhoneCallInfo(caller_known=True, can_transfer=False))
    assert "ask_sms_consent" not in build_system_prompt(store_name="x")
