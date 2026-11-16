"""
The two Razorpay API calls we make, and the two signatures we check.

Signatures (HMAC-SHA256, hex):
    Checkout callback   HMAC(key_secret,     f"{order_id}|{payment_id}")
                        proves the browser didn't invent a payment id for our order
    Webhook             HMAC(webhook_secret, raw request body)
                        proves Razorpay sent this exact body

HMAC is a hash keyed with a secret: without the secret you can't produce a valid
signature, and changing one byte of the message changes the whole signature.
"""

import hashlib
import hmac
import uuid

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

API_BASE = "https://api.razorpay.com/v1"
# (connect, read) seconds. Order creation happens while a booking row is locked, so a
# hanging provider must not hang us.
TIMEOUT_SECONDS = (3.05, 5)


class PaymentGatewayError(Exception):
    """
    Razorpay was unreachable, too slow, or refused the request.

    retryable: whether trying again later could succeed. Network errors, timeouts, 5xx and
    429 (rate limited) are temporary. Other 4xx mean the request itself is wrong (already
    refunded, bad payment id), so repeating it would fail the same way forever.
    """

    def __init__(self, message: str, retryable: bool = False):
        # Both values go into args: Celery pickles exceptions when it schedules a retry,
        # and unpickling rebuilds an exception as cls(*args). A value kept only as an
        # attribute, or a keyword-only parameter, makes that rebuild fail.
        super().__init__(message, retryable)
        self.retryable = retryable

    def __str__(self):
        return self.args[0]


def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _same(expected: str, received: str | None) -> bool:
    # compare_digest takes the same time however many characters match. A plain == stops
    # at the first difference, and that timing difference lets an attacker guess a valid
    # signature one character at a time.
    return received is not None and hmac.compare_digest(expected.encode(), received.encode())


def verify_webhook_signature(raw_body: bytes, signature: str | None) -> bool:
    secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not secret:
        return False  # not configured: reject everything rather than accept everything
    return _same(_hmac_hex(secret, raw_body), signature)


def verify_checkout_signature(order_id: str, payment_id: str, signature: str | None) -> bool:
    secret = settings.RAZORPAY_KEY_SECRET
    if not secret:
        return False
    return _same(_hmac_hex(secret, f"{order_id}|{payment_id}".encode()), signature)


class RazorpayGateway:
    def __init__(self, key_id: str, key_secret: str):
        self._session = requests.Session()
        self._session.auth = (key_id, key_secret)  # HTTP Basic auth, as Razorpay requires

    def create_order(self, *, amount_paise: int, currency: str, receipt: str, notes: dict) -> str:
        order = self._post(
            "/orders",
            {"amount": amount_paise, "currency": currency, "receipt": receipt, "notes": notes},
        )
        return order["id"]

    def refund(self, *, payment_id: str, amount_paise: int) -> str:
        refund = self._post(f"/payments/{payment_id}/refund", {"amount": amount_paise})
        return refund["id"]

    def _post(self, path: str, payload: dict) -> dict:
        try:
            response = self._session.post(API_BASE + path, json=payload, timeout=TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            raise PaymentGatewayError(f"razorpay unreachable: {exc}", retryable=True) from exc
        if response.status_code >= 400:
            raise PaymentGatewayError(
                f"razorpay {response.status_code}: {response.text[:300]}",
                retryable=response.status_code >= 500 or response.status_code == 429,
            )
        return response.json()


class FakeGateway:
    """
    Local development without a Razorpay account. Orders and refunds get fake ids; complete
    a payment with `manage.py simulate_payment`, which sends a properly signed webhook.
    """

    def create_order(self, *, amount_paise: int, currency: str, receipt: str, notes: dict) -> str:
        return f"order_fake{uuid.uuid4().hex[:14]}"

    def refund(self, *, payment_id: str, amount_paise: int) -> str:
        return f"rfnd_fake{uuid.uuid4().hex[:14]}"


def get_gateway():
    if settings.PAYMENTS_GATEWAY == "razorpay":
        if not (settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET):
            raise ImproperlyConfigured("PAYMENTS_GATEWAY=razorpay needs RAZORPAY_KEY_ID/SECRET")
        return RazorpayGateway(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
    if settings.PAYMENTS_GATEWAY == "fake":
        return FakeGateway()
    raise ImproperlyConfigured(f"Unknown PAYMENTS_GATEWAY: {settings.PAYMENTS_GATEWAY!r}")
