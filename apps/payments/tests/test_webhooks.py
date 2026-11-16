"""Webhook endpoint: signatures, exactly-once processing, ordering, and late payments."""

import json
from collections import Counter
from datetime import timedelta

import pytest
import redis
import responses as responses_lib
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.bookings import services as booking_services
from apps.bookings.concurrency import run_in_parallel
from apps.bookings.exceptions import SeatUnavailable
from apps.bookings.models import Booking
from apps.events.models import Event, Seat
from apps.payments import gateway
from apps.payments.models import Payment, WebhookEvent
from apps.payments.services import issue_refund
from apps.payments.simulation import payment_event, refund_event, signed_request
from apps.payments.tasks import REFUND_MAX_RETRIES

URL = reverse("payments:razorpay-webhook")


@pytest.fixture
def deliver(settings):
    """deliver(payload, event_id=None) -> response, posted the way Razorpay would."""

    def _deliver(payload, event_id=None, secret=None):
        body, headers = signed_request(
            payload, secret or settings.RAZORPAY_WEBHOOK_SECRET, event_id=event_id
        )
        return Client().post(
            URL,
            data=body,
            content_type="application/json",
            headers={k: v for k, v in headers.items() if k != "Content-Type"},
        )

    return _deliver


@pytest.fixture
def refund_api(razorpay):
    razorpay.add(
        responses_lib.POST,
        f"{gateway.API_BASE}/payments/pay_1/refund",
        json={"id": "rfnd_1", "status": "processed"},
    )
    return razorpay


def captured(payment, payment_id="pay_1", event="payment.captured", amount=None):
    return payment_event(
        event=event,
        order_id=payment.provider_order_id,
        payment_id=payment_id,
        amount_paise=amount if amount is not None else payment.amount_paise,
    )


def _state(payment):
    payment.refresh_from_db()
    booking = payment.booking
    booking.refresh_from_db()
    seat = Seat.objects.get(pk=booking.seat_id)
    return payment.status, booking.status, seat.status


# --- signature ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_unsigned_or_forged_webhook_is_rejected_and_changes_nothing(deliver, payment):
    forged = deliver(captured(payment), secret="not-the-real-secret")
    unsigned = Client().post(
        URL, data=json.dumps(captured(payment)), content_type="application/json"
    )

    assert (forged.status_code, unsigned.status_code) == (400, 400)
    assert not WebhookEvent.objects.exists()
    assert _state(payment) == ("created", "pending", "held")


@pytest.mark.django_db
def test_body_tampered_after_signing_is_rejected(settings, payment):
    body, headers = signed_request(captured(payment), settings.RAZORPAY_WEBHOOK_SECRET)
    tampered = body.replace(b"49900", b"100")

    response = Client().post(
        URL,
        data=tampered,
        content_type="application/json",
        headers={"X-Razorpay-Signature": headers["X-Razorpay-Signature"]},
    )

    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_needs_an_event_id(settings, payment):
    body, headers = signed_request(captured(payment), settings.RAZORPAY_WEBHOOK_SECRET)

    response = Client().post(
        URL,
        data=body,
        content_type="application/json",
        headers={"X-Razorpay-Signature": headers["X-Razorpay-Signature"]},
    )

    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_rejects_get(payment):
    assert Client().get(URL).status_code == 405


# --- the happy path ------------------------------------------------------------------------


@pytest.mark.django_db
def test_captured_payment_confirms_the_booking(deliver, payment):
    response = deliver(captured(payment))

    assert response.status_code == 200
    assert response.json() == {"status": "confirmed"}
    assert _state(payment) == ("captured", "confirmed", "booked")
    payment.refresh_from_db()
    assert payment.provider_payment_id == "pay_1"
    assert payment.captured_at is not None


@pytest.mark.django_db
def test_confirmed_seat_cannot_be_taken_after_the_hold_time(deliver, payment, make_user):
    deliver(captured(payment))
    Booking.objects.filter(pk=payment.booking_id).update(
        hold_expires_at=timezone.now() - timedelta(minutes=1)
    )

    with pytest.raises(SeatUnavailable):
        booking_services.book_seat_pessimistic(user=make_user(), seat_id=payment.booking.seat_id)
    assert booking_services.release_expired_holds() == 0


# --- duplicates ------------------------------------------------------------------------------


@pytest.mark.django_db
def test_same_event_delivered_twice_is_processed_once(deliver, payment):
    first = deliver(captured(payment), event_id="evt_1")
    second = deliver(captured(payment), event_id="evt_1")

    assert (first.json(), second.json()) == ({"status": "confirmed"}, {"status": "duplicate"})
    assert second.status_code == 200  # 2xx, or Razorpay keeps retrying
    assert WebhookEvent.objects.count() == 1


@pytest.mark.django_db
def test_order_paid_after_payment_captured_is_a_no_op(deliver, payment):
    # Razorpay sends both events for one payment, with different event ids.
    deliver(captured(payment, event="payment.captured"))

    response = deliver(captured(payment, event="order.paid"))

    assert response.json() == {"status": "already_processed"}
    assert WebhookEvent.objects.count() == 2
    assert _state(payment) == ("captured", "confirmed", "booked")


@pytest.mark.django_db(transaction=True)
def test_concurrent_duplicate_deliveries_are_processed_exactly_once(settings, customer, make_event):
    seat = make_event().seats.first()
    booking = booking_services.book_seat(user=customer, seat_id=seat.pk)
    payment = Payment.objects.create(
        booking=booking, provider_order_id="order_race", amount_paise=49900, currency="INR"
    )
    body, headers = signed_request(captured(payment), settings.RAZORPAY_WEBHOOK_SECRET, "evt_race")
    headers.pop("Content-Type")

    def deliver_once():
        return (
            Client().post(URL, data=body, content_type="application/json", headers=headers).json()
        )

    outcomes = run_in_parallel(deliver_once, [()] * 10)

    assert [o.error for o in outcomes if o.error] == []
    results = Counter(o.value["status"] for o in outcomes)
    print(f"\n10 simultaneous deliveries of one event -> {dict(results)}")
    assert results == {"confirmed": 1, "duplicate": 9}
    assert WebhookEvent.objects.count() == 1
    assert _state(payment) == ("captured", "confirmed", "booked")


# --- out of order -----------------------------------------------------------------------------


@pytest.mark.django_db
def test_failure_reported_after_success_cannot_undo_it(deliver, payment):
    deliver(captured(payment))

    late_failure = payment_event(
        event="payment.failed", order_id=payment.provider_order_id, payment_id="pay_0",
        amount_paise=payment.amount_paise,
    )  # fmt: skip
    response = deliver(late_failure)

    assert response.json() == {"status": "already_processed"}
    assert _state(payment) == ("captured", "confirmed", "booked")


@pytest.mark.django_db
def test_failed_attempt_then_successful_retry(deliver, payment):
    failure = payment_event(
        event="payment.failed", order_id=payment.provider_order_id, payment_id="pay_0",
        amount_paise=payment.amount_paise,
    )  # fmt: skip

    assert deliver(failure).json() == {"status": "failed"}
    assert _state(payment) == ("failed", "pending", "held")  # seat stays held for the retry

    assert deliver(captured(payment)).json() == {"status": "confirmed"}
    assert _state(payment) == ("captured", "confirmed", "booked")
    assert payment.failure_reason == ""  # the earlier decline no longer applies


# --- the hard cases: money arrives but the seat can't be given --------------------------------


@pytest.mark.django_db
def test_late_payment_still_gets_the_seat_if_nobody_took_it(deliver, payment):
    Booking.objects.filter(pk=payment.booking_id).update(
        hold_expires_at=timezone.now() - timedelta(minutes=1)
    )
    booking_services.release_expired_holds()  # swept: booking expired, seat available
    assert _state(payment) == ("created", "expired", "available")

    assert deliver(captured(payment)).json() == {"status": "confirmed"}

    assert _state(payment) == ("captured", "confirmed", "booked")


@pytest.mark.django_db
def test_overdue_but_unswept_hold_is_still_honoured(deliver, payment):
    Booking.objects.filter(pk=payment.booking_id).update(
        hold_expires_at=timezone.now() - timedelta(minutes=1)
    )

    assert deliver(captured(payment)).json() == {"status": "confirmed"}


@pytest.mark.django_db
def test_late_payment_for_a_seat_someone_else_took_is_refunded(
    settings, deliver, payment, make_user, refund_api, django_capture_on_commit_callbacks
):
    # The hold runs out (timestamp passed, Redis key gone) and a rival takes the seat.
    Booking.objects.filter(pk=payment.booking_id).update(
        hold_expires_at=timezone.now() - timedelta(minutes=1)
    )
    redis.Redis.from_url(settings.REDIS_URL).delete(f"seat_hold:{payment.booking.seat_id}")
    rival = booking_services.book_seat(user=make_user(), seat_id=payment.booking.seat_id)

    # execute=True runs on_commit callbacks (the refund task) as if the transaction committed.
    with django_capture_on_commit_callbacks(execute=True):
        response = deliver(captured(payment))

    assert response.json() == {"status": "refund_pending"}
    payment.refresh_from_db()
    assert payment.status == "refunded"
    assert payment.provider_refund_id == "rfnd_1"
    assert "taken" in payment.failure_reason
    rival.refresh_from_db()
    assert rival.status == Booking.Status.PENDING  # the rival's hold is untouched
    assert len([c for c in refund_api.calls if c.request.url.endswith("/refund")]) == 1


@pytest.mark.django_db
def test_payment_for_a_cancelled_booking_is_refunded(
    deliver, payment, refund_api, django_capture_on_commit_callbacks
):
    booking_services.cancel_booking(booking=payment.booking)

    with django_capture_on_commit_callbacks(execute=True):
        assert deliver(captured(payment)).json() == {"status": "refund_pending"}

    assert _state(payment) == ("refunded", "cancelled", "available")


@pytest.mark.django_db
def test_payment_for_a_cancelled_event_is_refunded(
    deliver, payment, refund_api, django_capture_on_commit_callbacks
):
    Event.objects.filter(pk=payment.booking.seat.event_id).update(status=Event.Status.CANCELLED)

    with django_capture_on_commit_callbacks(execute=True):
        assert deliver(captured(payment)).json() == {"status": "refund_pending"}

    payment.refresh_from_db()
    assert payment.status == "refunded"


@pytest.mark.django_db
def test_wrong_amount_is_refunded_not_confirmed(
    deliver, payment, refund_api, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = deliver(captured(payment, amount=100))

    assert response.json() == {"status": "refund_pending"}
    status, booking_status, _ = _state(payment)
    assert (status, booking_status) == ("refunded", "pending")


@pytest.mark.django_db
def test_refund_is_not_issued_until_the_transaction_commits(
    deliver, payment, make_user, refund_api
):
    # Inside a test transaction nothing commits, so the on_commit hook must not have fired.
    booking_services.cancel_booking(booking=payment.booking)

    deliver(captured(payment))

    payment.refresh_from_db()
    assert payment.status == "refund_pending"
    assert not [c for c in refund_api.calls if c.request.url.endswith("/refund")]


@pytest.mark.django_db
def test_refund_failure_leaves_the_refund_owed(
    deliver, payment, razorpay, django_capture_on_commit_callbacks
):
    razorpay.add(
        responses_lib.POST, f"{gateway.API_BASE}/payments/pay_1/refund", status=503, json={}
    )
    booking_services.cancel_booking(booking=payment.booking)

    with django_capture_on_commit_callbacks(execute=True):
        response = deliver(captured(payment))

    # The refund runs as a separate task: its failure doesn't fail the webhook (Razorpay
    # mustn't resend it), and its rollback leaves the debt recorded for another attempt.
    assert response.status_code == 200
    payment.refresh_from_db()
    assert payment.status == "refund_pending"  # still owed: retry_stuck_refunds will find it
    # A 503 is temporary, so the task retried. Eager mode runs retries immediately instead
    # of after the backoff delay: the first attempt plus every retry happened here.
    refund_calls = [c for c in razorpay.calls if c.request.url.endswith("/refund")]
    assert len(refund_calls) == 1 + REFUND_MAX_RETRIES


@pytest.mark.django_db
def test_refund_processed_webhook_and_task_agree(deliver, payment, refund_api):
    booking_services.cancel_booking(booking=payment.booking)
    deliver(captured(payment))  # owed, task not run (no commit in this test)

    response = deliver(refund_event(payment_id="pay_1", refund_id="rfnd_1", amount_paise=49900))

    assert response.json() == {"status": "refunded"}
    assert issue_refund(payment.pk).status == "refunded"  # the task finds nothing left to do
    assert not [c for c in refund_api.calls if c.request.url.endswith("/refund")]


# --- other events ------------------------------------------------------------------------------


@pytest.mark.django_db
def test_unknown_order_is_acknowledged_and_stored(deliver):
    payload = payment_event(
        event="payment.captured", order_id="order_not_ours", payment_id="pay_x", amount_paise=100
    )

    response = deliver(payload)

    assert response.json() == {"status": "unknown_order"}
    assert WebhookEvent.objects.get().outcome == "unknown_order"


@pytest.mark.django_db
def test_unhandled_event_types_are_acknowledged(deliver):
    response = deliver({"event": "settlement.processed", "payload": {}})

    assert response.json() == {"status": "ignored"}
