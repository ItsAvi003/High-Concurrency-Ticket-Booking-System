"""The browser's verify path, its race with the webhook, and the state machine rules."""

from collections import Counter

import pytest
from django.test import Client
from django.urls import reverse

from apps.bookings import services as booking_services
from apps.bookings.concurrency import run_in_parallel
from apps.payments import gateway
from apps.payments.models import InvalidPaymentTransition, Payment
from apps.payments.simulation import payment_event, signed_request

VERIFY_URL = reverse("payments:payment-verify")
WEBHOOK_URL = reverse("payments:razorpay-webhook")


def checkout_result(settings, order_id, payment_id="pay_1", signature=None):
    good = gateway._hmac_hex(settings.RAZORPAY_KEY_SECRET, f"{order_id}|{payment_id}".encode())
    return {
        "razorpay_order_id": order_id,
        "razorpay_payment_id": payment_id,
        "razorpay_signature": signature if signature is not None else good,
    }


# --- verify endpoint -------------------------------------------------------------------------


@pytest.mark.django_db
def test_verified_checkout_confirms_the_booking(settings, client_for, customer, payment):
    response = client_for(customer).post(
        VERIFY_URL, checkout_result(settings, payment.provider_order_id)
    )

    assert response.status_code == 200, response.json()
    assert (response.json()["status"], response.json()["booking_status"]) == (
        "captured",
        "confirmed",
    )


@pytest.mark.django_db
def test_forged_checkout_signature_is_rejected(settings, client_for, customer, payment):
    response = client_for(customer).post(
        VERIFY_URL, checkout_result(settings, payment.provider_order_id, signature="0" * 64)
    )

    assert response.status_code == 400
    payment.refresh_from_db()
    assert payment.status == Payment.Status.CREATED


@pytest.mark.django_db
def test_cannot_verify_someone_elses_order(settings, client_for, make_user, payment):
    response = client_for(make_user()).post(
        VERIFY_URL, checkout_result(settings, payment.provider_order_id)
    )

    assert response.status_code == 404


@pytest.mark.django_db
def test_verify_then_webhook_confirms_once(settings, client_for, customer, payment):
    client_for(customer).post(VERIFY_URL, checkout_result(settings, payment.provider_order_id))
    body, headers = signed_request(
        payment_event(
            event="payment.captured", order_id=payment.provider_order_id, payment_id="pay_1",
            amount_paise=payment.amount_paise,
        ),
        settings.RAZORPAY_WEBHOOK_SECRET,
    )  # fmt: skip
    headers.pop("Content-Type")

    response = Client().post(
        WEBHOOK_URL, data=body, content_type="application/json", headers=headers
    )

    assert response.json() == {"status": "already_processed"}


@pytest.mark.django_db(transaction=True)
def test_browser_and_webhook_racing_confirm_exactly_once(
    settings, customer, make_event, client_for
):
    seat = make_event().seats.first()
    booking = booking_services.book_seat(user=customer, seat_id=seat.pk)
    payment = Payment.objects.create(
        booking=booking, provider_order_id="order_both", amount_paise=49900, currency="INR"
    )
    browser = client_for(customer)
    body, headers = signed_request(
        payment_event(
            event="payment.captured", order_id="order_both", payment_id="pay_1",
            amount_paise=49900,
        ),
        settings.RAZORPAY_WEBHOOK_SECRET,
    )  # fmt: skip
    headers.pop("Content-Type")

    def via_browser():
        browser.post(VERIFY_URL, checkout_result(settings, "order_both"))
        return "browser"

    def via_webhook():
        Client().post(WEBHOOK_URL, data=body, content_type="application/json", headers=headers)
        return "webhook"

    outcomes = run_in_parallel(lambda path: path(), [(via_browser,), (via_webhook,)] * 5)

    assert [o.error for o in outcomes if o.error] == []
    assert Counter(o.value for o in outcomes) == {"browser": 5, "webhook": 5}
    payment.refresh_from_db()
    booking.refresh_from_db()
    assert (payment.status, booking.status) == ("captured", "confirmed")
    assert payment.provider_payment_id == "pay_1"


# --- the state machine itself ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "target", "allowed"),
    [
        ("created", "captured", True),
        ("created", "failed", True),
        ("failed", "captured", True),
        ("created", "refund_pending", True),
        ("refund_pending", "refunded", True),
        ("captured", "failed", False),  # a late failure can't undo a capture
        ("captured", "created", False),
        ("refunded", "captured", False),
        ("refund_pending", "captured", False),
        ("created", "refunded", False),  # can't refund money that never arrived
    ],
)
def test_payment_transitions(current, target, allowed):
    payment = Payment(status=current)

    if allowed:
        payment.transition_to(target)
        assert payment.status == target
    else:
        with pytest.raises(InvalidPaymentTransition):
            payment.transition_to(target)
