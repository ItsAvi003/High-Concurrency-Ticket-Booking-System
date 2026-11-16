"""
Money in, seats out.

Two paths can report the same payment: the browser (verify endpoint, signed by Razorpay
Checkout) and Razorpay's server (webhook). Either may arrive first, both may arrive, and
webhooks may be retried, duplicated or out of order. They all end in record_capture(),
which locks the same rows in the same order and treats repeats as no-ops, so the outcome
is the same however many reports arrive.

Lock order everywhere: seat -> booking -> payment. It matches the booking services
(seat -> booking), so these paths can't deadlock with booking, cancel or the sweeper.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.bookings.models import Booking
from apps.events.models import Event, Seat
from apps.notifications.services import queue_confirmation
from apps.payments.exceptions import (
    AmountBelowMinimum,
    BookingNotPayable,
    PaymentProviderUnavailable,
)
from apps.payments.gateway import PaymentGatewayError, get_gateway
from apps.payments.models import Payment, WebhookEvent

logger = logging.getLogger(__name__)

MIN_AMOUNT_PAISE = 100  # Razorpay's minimum order amount is 1 rupee

CAPTURE_EVENTS = {"payment.captured", "order.paid"}


def to_paise(amount: Decimal) -> int:
    return int((amount * 100).to_integral_exact())


# --- Starting a payment ---------------------------------------------------------------------


def start_payment(*, booking: Booking) -> tuple[Payment, bool]:
    """
    Return the Razorpay order for this booking, creating it on the first call.
    The bool says whether it was created now. Repeat calls return the same order.
    """
    with transaction.atomic():
        # Lock the booking so two simultaneous "pay" clicks can't both create an order.
        booking = Booking.objects.select_for_update().get(pk=booking.pk)
        if booking.status != Booking.Status.PENDING or booking.hold_expired:
            raise BookingNotPayable()

        existing = Payment.objects.filter(booking=booking).first()
        if existing is not None:
            return existing, False

        amount_paise = to_paise(booking.amount)
        if amount_paise < MIN_AMOUNT_PAISE:
            raise AmountBelowMinimum()

        # A deliberate exception to "no network calls inside a transaction": holding the
        # booking lock across this call is what makes a second click wait and then find
        # this order, instead of creating another one. The timeout bounds how long. If the
        # call fails, nothing is saved; an order Razorpay did create is simply never paid.
        try:
            order_id = get_gateway().create_order(
                amount_paise=amount_paise,
                currency=settings.PAYMENTS_CURRENCY,
                receipt=f"booking_{booking.pk}",
                notes={"booking_id": str(booking.pk)},
            )
        except PaymentGatewayError as exc:
            logger.warning("order creation failed", extra={"booking_id": booking.pk})
            raise PaymentProviderUnavailable() from exc

        payment = Payment.objects.create(
            booking=booking,
            provider_order_id=order_id,
            amount_paise=amount_paise,
            currency=settings.PAYMENTS_CURRENCY,
        )
    return payment, True


# --- Money arrived ---------------------------------------------------------------------------


def record_capture(
    *, order_id: str, payment_id: str, amount_paise: int, currency: str
) -> tuple[Payment | None, str]:
    """
    Razorpay says payment_id was captured on order_id. Confirm the booking, or, if the seat
    can no longer be given, owe a refund. Returns (payment, outcome).
    """
    payment = Payment.objects.filter(provider_order_id=order_id).select_related("booking").first()
    if payment is None:
        logger.warning("capture for an unknown order", extra={"order_id": order_id})
        return None, "unknown_order"

    with transaction.atomic():
        seat = (
            Seat.objects.select_related("event")
            .select_for_update(of=("self",))
            .get(pk=payment.booking.seat_id)
        )
        booking = Booking.objects.select_for_update().get(pk=payment.booking_id)
        payment = Payment.objects.select_for_update().get(pk=payment.pk)

        if payment.status in Payment.MONEY_RECEIVED:
            if payment.provider_payment_id != payment_id:
                # A second, different payment on an order already paid. Rare, but it's a
                # real double charge: a person has to look at it.
                logger.critical(
                    "second payment captured on a paid order",
                    extra={"order_id": order_id, "payment_id": payment_id},
                )
            return payment, "already_processed"

        payment.provider_payment_id = payment_id
        if amount_paise != payment.amount_paise or currency != payment.currency:
            logger.error(
                "captured amount does not match the order",
                extra={"order_id": order_id, "amount_paise": amount_paise, "currency": currency},
            )
            return _owe_refund(payment, "amount mismatch"), "refund_pending"

        refusal = _reason_seat_cannot_be_given(booking, seat)
        if refusal:
            logger.warning(
                "payment arrived but the seat can't be given",
                extra={"booking_id": booking.pk, "reason": refusal},
            )
            return _owe_refund(payment, refusal), "refund_pending"

        booking.status = Booking.Status.CONFIRMED
        booking.save(update_fields=["status", "updated_at"])
        Seat.objects.filter(pk=seat.pk).update(status=Seat.Status.BOOKED, version=F("version") + 1)
        payment.transition_to(Payment.Status.CAPTURED)
        payment.captured_at = timezone.now()
        payment.failure_reason = ""  # an earlier failed attempt is no longer the story
        payment.save()
        # Ticket PDF and email, queued only once the confirmation is really saved.
        transaction.on_commit(lambda: queue_confirmation(booking.pk))
    return payment, "confirmed"


def _reason_seat_cannot_be_given(booking: Booking, seat: Seat) -> str:
    """Empty string if the customer gets the seat; otherwise why not. Caller holds the locks."""
    if seat.event.status != Event.Status.PUBLISHED or seat.event.starts_at <= timezone.now():
        return "event no longer open"
    if booking.status == Booking.Status.PENDING:
        # Still ours, even if hold_expires_at has passed: expiry only happens when someone
        # else wants the seat (lazy expiry) or the sweeper runs, and both would have changed
        # the booking's status under this same seat lock.
        return ""
    if booking.status == Booking.Status.EXPIRED:
        if seat.status == Seat.Status.AVAILABLE:
            return ""  # the hold ran out but nobody took the seat: give it to the payer
        return "hold expired and the seat was taken"
    if booking.status == Booking.Status.CANCELLED:
        return "booking was cancelled"  # the customer said no, even if the seat is free
    return f"booking is {booking.status}"


def _owe_refund(payment: Payment, reason: str) -> Payment:
    payment.transition_to(Payment.Status.REFUND_PENDING)
    payment.failure_reason = reason
    payment.save()
    # Only after commit: a task started earlier could run before this row is visible, or
    # refund money for a transaction that then rolled back.
    from apps.payments.tasks import refund_payment  # tasks imports this module

    transaction.on_commit(lambda: refund_payment.delay(payment.pk))
    return payment


def record_failure(*, order_id: str, payment_id: str, reason: str) -> str:
    with transaction.atomic():
        payment = Payment.objects.select_for_update().filter(provider_order_id=order_id).first()
        if payment is None:
            return "unknown_order"
        if payment.status in Payment.MONEY_RECEIVED:
            # Webhooks can arrive out of order: a failed attempt reported after a successful
            # one must not undo the success.
            return "already_processed"
        payment.transition_to(Payment.Status.FAILED)
        payment.failure_reason = reason[:255]
        payment.save()
    return "failed"


# --- Refunds -------------------------------------------------------------------------------


def issue_refund(payment_pk: int) -> Payment:
    """
    Called by the refund task. Holds the payment lock across the API call so two runs of
    the task can't both send a refund. If Razorpay fails, everything rolls back and the
    payment stays REFUND_PENDING for the next attempt.
    """
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_pk)
        if payment.status != Payment.Status.REFUND_PENDING:
            return payment  # already refunded (by an earlier run or a webhook)
        payment.provider_refund_id = get_gateway().refund(
            payment_id=payment.provider_payment_id, amount_paise=payment.amount_paise
        )
        payment.transition_to(Payment.Status.REFUNDED)
        payment.refunded_at = timezone.now()
        payment.save()
    logger.info("refund issued", extra={"payment_id": payment.pk})
    return payment


def mark_refund_failed(payment_pk: int, reason: str) -> Payment:
    """Razorpay refused the refund permanently. Park it where a person will see it."""
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_pk)
        if payment.status != Payment.Status.REFUND_PENDING:
            return payment
        payment.transition_to(Payment.Status.REFUND_FAILED)
        payment.failure_reason = reason[:255]
        payment.save()
    logger.critical("refund failed permanently", extra={"payment_id": payment.pk, "reason": reason})
    return payment


def stuck_refund_ids(*, older_than: timedelta) -> list[int]:
    """REFUND_PENDING payments untouched for a while: their task was lost or ran out of retries."""
    cutoff = timezone.now() - older_than
    return list(
        Payment.objects.filter(status=Payment.Status.REFUND_PENDING, updated_at__lt=cutoff)
        .order_by("updated_at")
        .values_list("pk", flat=True)[:100]
    )


def record_refund_processed(*, payment_id: str, refund_id: str) -> str:
    with transaction.atomic():
        payment = Payment.objects.select_for_update().filter(provider_payment_id=payment_id).first()
        if payment is None:
            return "unknown_payment"
        if payment.status not in (Payment.Status.REFUND_PENDING, Payment.Status.REFUND_FAILED):
            return "already_processed"
        payment.provider_refund_id = refund_id
        payment.transition_to(Payment.Status.REFUNDED)
        payment.refunded_at = timezone.now()
        payment.save()
    return "refunded"


# --- Webhooks ------------------------------------------------------------------------------


def handle_webhook(*, event_id: str, payload: dict) -> str:
    """
    Process a verified webhook exactly once. The event row and its effects commit together:

        - a duplicate delivery hits the unique event id and does nothing
        - a delivery processed at the same moment waits on that unique index until the first
          commits, then sees the duplicate
        - if processing fails, the event row rolls back too, so Razorpay's retry runs it again
    """
    event_type = payload.get("event", "")
    with transaction.atomic():
        try:
            with transaction.atomic():  # savepoint: a duplicate mustn't abort the outer block
                event = WebhookEvent.objects.create(
                    provider_event_id=event_id, event_type=event_type, payload=payload
                )
        except IntegrityError:
            return "duplicate"

        outcome = _dispatch(event_type, payload)
        event.outcome = outcome
        event.save(update_fields=["outcome"])
    return outcome


def _dispatch(event_type: str, payload: dict) -> str:
    # A missing key raises KeyError and the webhook gets a 500. Deliberately: a body signed
    # by Razorpay that we can't read means our code is wrong, and Razorpay's retries keep
    # the event until we fix it.
    if event_type in CAPTURE_EVENTS:
        entity = payload["payload"]["payment"]["entity"]
        _, outcome = record_capture(
            order_id=entity["order_id"],
            payment_id=entity["id"],
            amount_paise=entity["amount"],
            currency=entity["currency"],
        )
        return outcome
    if event_type == "payment.failed":
        entity = payload["payload"]["payment"]["entity"]
        return record_failure(
            order_id=entity["order_id"],
            payment_id=entity["id"],
            reason=entity.get("error_description") or "payment failed",
        )
    if event_type == "refund.processed":
        entity = payload["payload"]["refund"]["entity"]
        return record_refund_processed(payment_id=entity["payment_id"], refund_id=entity["id"])
    return "ignored"  # stored, but nothing to do (Razorpay sends many event types)
