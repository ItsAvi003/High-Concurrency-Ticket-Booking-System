import json

import pytest
import responses as responses_lib

from apps.payments import gateway
from apps.payments.gateway import PaymentGatewayError, RazorpayGateway

from .conftest import ORDERS_URL

# --- signatures --------------------------------------------------------------------------


def _sign(secret, message: bytes) -> str:
    return gateway._hmac_hex(secret, message)


def test_valid_webhook_signature_is_accepted(settings):
    body = b'{"event":"payment.captured"}'

    assert gateway.verify_webhook_signature(body, _sign(settings.RAZORPAY_WEBHOOK_SECRET, body))


def test_one_changed_byte_invalidates_the_webhook_signature(settings):
    body = b'{"amount":49900}'
    signature = _sign(settings.RAZORPAY_WEBHOOK_SECRET, body)

    assert not gateway.verify_webhook_signature(b'{"amount":99900}', signature)


def test_signature_made_with_another_secret_is_rejected():
    body = b"{}"

    assert not gateway.verify_webhook_signature(body, _sign("attacker-guess", body))


@pytest.mark.parametrize("signature", [None, "", "not-hex", "é" * 64])
def test_missing_or_garbage_signature_is_rejected(signature):
    assert not gateway.verify_webhook_signature(b"{}", signature)


def test_webhooks_are_rejected_when_no_secret_is_configured(settings):
    settings.RAZORPAY_WEBHOOK_SECRET = ""

    # Fail closed: with no secret, even a "signature" over the empty key must not pass.
    assert not gateway.verify_webhook_signature(b"{}", _sign("", b"{}"))


def test_checkout_signature_covers_order_and_payment(settings):
    good = _sign(settings.RAZORPAY_KEY_SECRET, b"order_1|pay_1")

    assert gateway.verify_checkout_signature("order_1", "pay_1", good)
    # Reusing a real signature with someone else's payment id doesn't work.
    assert not gateway.verify_checkout_signature("order_1", "pay_2", good)
    assert not gateway.verify_checkout_signature("order_2", "pay_1", good)


# --- API client ---------------------------------------------------------------------------


@responses_lib.activate
def test_create_order_sends_amount_in_paise_with_basic_auth():
    responses_lib.add(responses_lib.POST, ORDERS_URL, json={"id": "order_abc"})

    order_id = RazorpayGateway("rzp_test_key", "secret").create_order(
        amount_paise=49900, currency="INR", receipt="booking_7", notes={"booking_id": "7"}
    )

    assert order_id == "order_abc"
    sent = responses_lib.calls[0].request
    assert json.loads(sent.body) == {
        "amount": 49900,
        "currency": "INR",
        "receipt": "booking_7",
        "notes": {"booking_id": "7"},
    }
    assert sent.headers["Authorization"].startswith("Basic ")


@responses_lib.activate
def test_refund_posts_to_the_payment():
    url = f"{gateway.API_BASE}/payments/pay_1/refund"
    responses_lib.add(responses_lib.POST, url, json={"id": "rfnd_1", "status": "processed"})

    assert RazorpayGateway("k", "s").refund(payment_id="pay_1", amount_paise=49900) == "rfnd_1"
    assert json.loads(responses_lib.calls[0].request.body) == {"amount": 49900}


@responses_lib.activate
def test_razorpay_error_status_becomes_gateway_error():
    responses_lib.add(
        responses_lib.POST, ORDERS_URL, status=400, json={"error": {"code": "BAD_REQUEST_ERROR"}}
    )

    with pytest.raises(PaymentGatewayError, match="400"):
        RazorpayGateway("k", "s").create_order(
            amount_paise=1, currency="INR", receipt="r", notes={}
        )


@responses_lib.activate
def test_network_failure_becomes_gateway_error():
    import requests

    responses_lib.add(responses_lib.POST, ORDERS_URL, body=requests.ConnectTimeout("timed out"))

    with pytest.raises(PaymentGatewayError, match="unreachable"):
        RazorpayGateway("k", "s").create_order(
            amount_paise=1, currency="INR", receipt="r", notes={}
        )


def test_razorpay_gateway_requires_keys(settings):
    from django.core.exceptions import ImproperlyConfigured

    settings.RAZORPAY_KEY_SECRET = ""

    with pytest.raises(ImproperlyConfigured):
        gateway.get_gateway()


def test_fake_gateway_needs_no_keys(settings):
    settings.PAYMENTS_GATEWAY = "fake"
    settings.RAZORPAY_KEY_ID = settings.RAZORPAY_KEY_SECRET = ""

    fake = gateway.get_gateway()

    assert fake.create_order(amount_paise=100, currency="INR", receipt="r", notes={}).startswith(
        "order_fake"
    )
